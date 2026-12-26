# @pkg 模块：原生界面（透明状态栏 / 全屏视频 / 悬浮控制条 / 底部悬浮指标）
from .base import _dp, _log, _toast  # @pkg
from .call import (attach_surfaces, _connect_by_topic, detach_surfaces,  # @pkg
                   hangup, set_hook, set_own, set_peer_state, snapshot,  # @pkg
                   toggle_mute)  # @pkg
from .ui import (_ACCENT, _BG, _CARD, _CARD2, _INK, _LINE, _MUTED, _OK,  # @pkg
                 _WARN, _click_class, _key_class, _rounded)  # @pkg
# @pkg 分隔线（组装时整行剔除）
import json
import os
import threading
import time

_TOPIC_FILE = "rtc_topics.json"
_TOPIC_MAX = 20
_UI_FILE = "rtc_ui.json"

# 悬浮层用半透明黒，视频画面从底下透出来，不占布局空间。
_CHIP_ON = _ACCENT
_CHIP_MUTE = _WARN
# 控件背景/文字默认值：70% 不透明的黑色衬底 + 白字（可在界面设置里改）
# alpha=信息条/设置面板底色透明度，chip=控制按钮底色透明度，都是 0~100 无级
_THEME_DEF = {"alpha": 70, "chip": 70, "bg": "#000000", "fg": "#FFFFFF"}
_FG_CHOICES = (("#FFFFFF", "白"), ("#E8EAED", "灰"), ("#FFE082", "黄"),
               ("#80DEEA", "青"))

# 摄像头选择用位掩码：1=前摄，2=后摄，3=前后同时（即双流），0=不采集（纯语音）
_MASK_FRONT = 1
_MASK_BACK = 2
_MASK_DUAL = 3

_SEEK_CLS = {}


def _seek_class():
    """SeekBar 拖动监听代理（dynamic_proxy 类只生成一次）。"""
    cls = _SEEK_CLS.get("cls")
    if cls is None:
        from android.widget import SeekBar
        from java import dynamic_proxy

        class OnSeekProxy(dynamic_proxy(SeekBar.OnSeekBarChangeListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onProgressChanged(self, _seek, progress, from_user):
                if self.fn is not None:
                    try:
                        self.fn(int(progress), bool(from_user))
                    except BaseException as error:
                        _log("seek", error)

            def onStartTrackingTouch(self, _seek):
                pass

            def onStopTrackingTouch(self, _seek):
                pass

        _SEEK_CLS["cls"] = OnSeekProxy
        cls = OnSeekProxy
    return cls


def _sel_out(mask):
    """掩码 -> (media, cam, dual)：底层按“主摄 + 是否双流”表达。"""
    mask = _num(mask, _MASK_FRONT) & _MASK_DUAL
    if mask == 0:
        return "audio", 0, False
    if mask == _MASK_DUAL:
        return "video", 0, True
    return "video", (0 if mask == _MASK_FRONT else 1), False


def _mask_of(cam, dual, media="video"):
    """底层状态 -> 掩码；纯语音（media!=video）时没有任何摄像头高亮。"""
    if str(media or "video") != "video":
        return 0
    if dual:
        return _MASK_DUAL
    return _MASK_BACK if _num(cam) == 1 else _MASK_FRONT


def _alpha_hex(bg, alpha):
    """"#000000" + 70 -> "#B3000000"（只包住控件本身，不铺屏）。"""
    text = str(bg or "#000000").lstrip("#")
    if len(text) == 8:
        text = text[2:]
    if len(text) != 6:
        text = "000000"
    try:
        percent = max(0, min(100, int(alpha)))
    except Exception:
        percent = 70
    return "#%02X%s" % (int(round(percent * 2.55)), text)


def _fmt_clock(seconds):
    seconds = max(0, int(seconds or 0))
    return "%02d:%02d" % (seconds // 60, seconds % 60)


def _num(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def _ms(value):
    """-1 表示还没采样到，界面显示成 - 而不是 -1ms。"""
    try:
        value = int(value)
    except Exception:
        return "-"
    if value < 0:
        return "-"
    return "%dms" % value


def _inset(context, name, fallback):
    """取系统状态栏/导航栏高度（px），异常时用 fallback dp。"""
    try:
        res = context.getResources()
        res_id = int(res.getIdentifier(name, "dimen", "android"))
        if res_id > 0:
            return int(res.getDimensionPixelSize(res_id))
    except Exception as error:
        _log("inset " + name, error)
    return _dp(context, fallback)


def _topics_path(context):
    try:
        return os.path.join(str(context.getFilesDir().getAbsolutePath()), _TOPIC_FILE)
    except Exception as error:
        _log("topics path", error)
        return ""


def _load_topics(context):
    path = _topics_path(context)
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception as error:
        _log("load topics", error)
        return []
    if not isinstance(data, list):
        return []
    items = []
    for value in data:
        value = str(value or "").strip()
        if value and value not in items:
            items.append(value)
    return items[:_TOPIC_MAX]


def _save_topics(context, topics):
    path = _topics_path(context)
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(list(topics)[:_TOPIC_MAX], handle, ensure_ascii=False)
    except Exception as error:
        _log("save topics", error)


def _ui_path(context):
    base = _topics_path(context)
    if not base:
        return ""
    return os.path.join(os.path.dirname(base), _UI_FILE)


def _load_theme(context):
    """控件背景/文字：读不到就用默认（70% 黑底 + 白字）。"""
    theme = dict(_THEME_DEF)
    path = _ui_path(context)
    if not path or not os.path.isfile(path):
        return theme
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception as error:
        _log("load theme", error)
        return theme
    if isinstance(data, dict):
        for key in ("alpha", "chip", "bg", "fg"):
            if key in data:
                theme[key] = data[key]
    return theme


def _save_theme(context, theme):
    path = _ui_path(context)
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(dict(theme), handle, ensure_ascii=False)
    except Exception as error:
        _log("save theme", error)


class _Chips(object):
    """本机/对端两组控制按钮（语音 + 前摄 + 后摄），封装成一个控件。

    待命界面与视频界面引用的是同一个实例，因此两处长得一模一样；
    前摄与后摄可同时选中，同时选中即为双流，不再单独设“双流”按钮。
    """

    MODES = ("audio", "cam0", "cam1", "torch")

    def __init__(self, page):
        from android.view import Gravity
        from android.widget import LinearLayout
        self.buttons = {}
        self.rows = {}
        box = LinearLayout(page.context)
        box.setOrientation(LinearLayout.VERTICAL)
        for who, label in (("own", "本机"), ("peer", "对端")):
            row = LinearLayout(page.context)
            row.setOrientation(LinearLayout.HORIZONTAL)
            row.setGravity(Gravity.CENTER_VERTICAL)
            tag = page._tv(label, 11, _MUTED)
            row.addView(tag, page._lp(-2, -2, 0, 0, 0, 6, 0))
            for mode in self.MODES:
                chip = page._tv(page._chip_text(who, mode), 12, _INK)
                chip.setGravity(Gravity.CENTER)
                chip.setPadding(_dp(page.context, 12), _dp(page.context, 6),
                                _dp(page.context, 12), _dp(page.context, 6))
                chip.setOnClickListener(_click_class()(page._mode_click(who, mode)))
                row.addView(chip, page._lp(-2, -2, 0, 0, 0, 4, 0))
                self.buttons[(who, mode)] = chip
            self.rows[who] = row
            box.addView(row, page._lp(-1, -2, 0, 0, 0, 0, 2))
        self.view = box


class _Page(object):
    """一页搞定：顶栏悬浮在透明状态栏下 + 全屏视频 + 悬浮控制条 + 悬浮指标。

    设计约束：
    - 内容延伸到状态栏后面（状态栏透明），电量/时间始终可见；
    - 视频画面铺满整屏、不留黑边，信息层半透明浮在上方；
    - 顶部只有一行：视频时显示目标设备，待命时显示本机端点；
    - 通话中可分别控制【本机】与【对端】：语音 / 前摄 / 后摄 / 双流；
    - 待连接区可输入目标 topic 直连，输入过的 topic 实时落盘成列表；
    - 不提供任何呼叫/接听/监听开关，一切由 MQTT RPC 控制；
    - 刷新全部走 render()，只改文本与显隐，不重建 View（避免掉帧）。
    """

    def __init__(self, context):
        self.context = context
        self.root = None
        self.snap = {}
        self.peer_sig = ""
        self.topic_sig = ""
        self.labels = {}
        self.list_box = None
        self.topic_box = None
        self.scroll = None
        self.idle_box = None
        self.editor = None
        self.video_box = None
        self.overlay = None
        self.stack = None
        self.remote0 = None
        self.remote1 = None
        self.cells = {}          # 0/1 -> 对端画面格（含“对端前摄/后摄”标识）
        self.ptags = {}
        self.local_sv = None
        self.local_sv1 = None
        self.local_box = None
        self.lcells = {}         # 0/1 -> 本机预览格（含“前/后”标识）
        self._last_back = 0.0
        self.ctrl_box = None
        self.chips = None
        self._chips = {}
        self._rows = {}
        self._theme_saved = 0.0
        self._panel = None
        self._panel_open = False
        self._chip_sig = ""
        self._chip_hold = 0.0
        self._log_text = ""
        # 本机采集偏好：待命时先记着，建连后直接生效（mask 见文件头说明）
        self._local_sel = {"media": "video", "mask": _MASK_FRONT, "mute": False,
                           "torch": False}
        # 对端（本机遥控对端拍摄）：None 表示还不知道，跟随对端自报；
        # mute / torch 与摄像头是两件独立的事，单独记
        self._peer_sel = {"media": None, "mask": None, "mute": None, "torch": None}
        # 控件背景/文字：默认 70% 黑底 + 白字，可在这里的“设置”里改
        self._theme = _load_theme(context)
        self._prev = {}
        self._rate = {"fps": 0.0, "kbps": 0.0}
        self.sb_h = _inset(context, "status_bar_height", 24)
        self.nav_h = _inset(context, "navigation_bar_height", 48)
        self.topics = _load_topics(context)
        self._build()
        self._fullscreen()
        self._paint_theme()
        # 输入框不要抢默认焦点：否则一进页面就弹键盘。
        try:
            self.editor.clearFocus()
        except Exception:
            pass

    def _fullscreen(self):
        """状态栏透明但不隐藏：内容延伸到状态栏后面，电量/时间仍可见。"""
        try:
            from android.graphics import Color
            from android.view import WindowManager
            window = self.context.getWindow()
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            window.addFlags(WindowManager.LayoutParams.FLAG_DRAWS_SYSTEM_BAR_BACKGROUNDS)
            window.clearFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN)
            window.setStatusBarColor(int(Color.TRANSPARENT))
            window.setNavigationBarColor(int(Color.TRANSPARENT))
            # 进页面不自动弹键盘（点输入框再弹）
            window.setSoftInputMode(
                WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE
                | WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_HIDDEN)
            # LAYOUT_STABLE|LAYOUT_FULLSCREEN|LAYOUT_HIDE_NAVIGATION：不隐藏任何栏，
            # 只让内容延伸到系统栏后面，于是能透过顶栏看到电量。
            window.getDecorView().setSystemUiVisibility(int(0x100 | 0x400 | 0x200))
        except Exception as error:
            _log("fullscreen", error)

    def _tv(self, text, size=14, color=None, bold=False):
        from android.widget import TextView
        from android.graphics import Typeface
        tv = TextView(self.context)
        tv.setText(str(text))
        tv.setTextSize(float(size))
        tv.setTextColor(_color_arg(color or _INK))
        if bold:
            tv.setTypeface(Typeface.DEFAULT_BOLD)
        return tv

    def _row(self, horizontal=True):
        from android.widget import LinearLayout
        box = LinearLayout(self.context)
        box.setOrientation(LinearLayout.HORIZONTAL if horizontal else LinearLayout.VERTICAL)
        return box

    def _lp(self, w=-1, h=-2, weight=0.0, l=0, t=0, r=0, b=0):
        from android.view import ViewGroup
        from android.widget import LinearLayout
        params = LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT if w == -1 else (ViewGroup.LayoutParams.WRAP_CONTENT if w == -2 else w),
            ViewGroup.LayoutParams.MATCH_PARENT if h == -1 else (ViewGroup.LayoutParams.WRAP_CONTENT if h == -2 else h))
        if weight:
            params.weight = float(weight)
        params.setMargins(_dp(self.context, l), _dp(self.context, t),
                          _dp(self.context, r), _dp(self.context, b))
        return params

    def _build(self):
        from android.text import TextUtils
        from android.view import Gravity, SurfaceView, ViewGroup
        from android.widget import (Button, EditText, FrameLayout, LinearLayout,
                                    ScrollView)

        root = FrameLayout(self.context)
        root.setBackgroundColor(_color_arg(_BG))
        self.root = root

        # ---- 视频层：铺满整屏（含状态栏/导航栏后面），不留黑边
        box = FrameLayout(self.context)
        box.setBackgroundColor(_color_arg("#FF000000"))
        box.setVisibility(8)
        self.video_box = box
        root.addView(box, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))

        stack = LinearLayout(self.context)
        stack.setOrientation(LinearLayout.VERTICAL)
        self.stack = stack
        box.addView(stack, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))

        # 对端画面：每路一个格子，左上角标出这是“对端前摄 / 对端后摄”
        for idx, cap in ((0, "对端前摄"), (1, "对端后摄")):
            cell = FrameLayout(self.context)
            sv = SurfaceView(self.context)
            tag = self._tv(cap, 10, "#FFFFFFFF")
            tag.setBackground(_rounded(self.context, "#99000000", 6))
            tag.setPadding(_dp(self.context, 5), 0, _dp(self.context, 5), 0)
            cell.addView(sv, FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            tag_params = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            tag_params.gravity = Gravity.TOP | Gravity.LEFT
            tag_params.leftMargin = _dp(self.context, 6)
            tag_params.topMargin = _dp(self.context, 6)
            cell.addView(tag, tag_params)
            cell.setVisibility(8)
            self.cells[idx] = cell
            self.ptags[idx] = tag
            if idx == 0:
                self.remote0 = sv
            else:
                self.remote1 = sv
            stack.addView(cell, self._lp(-1, 0, 1 if idx == 0 else 0))

        # 本机预览：双流时前/后两路并排，各带“前/后”标识
        local_box = LinearLayout(self.context)
        local_box.setOrientation(LinearLayout.HORIZONTAL)
        self.local_box = local_box
        local_params = FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
        local_params.gravity = Gravity.BOTTOM | Gravity.RIGHT
        local_params.bottomMargin = self.nav_h + _dp(self.context, 116)
        local_params.rightMargin = _dp(self.context, 8)
        box.addView(local_box, local_params)
        for idx, cap in ((0, "前"), (1, "后")):
            cell = FrameLayout(self.context)
            sv = SurfaceView(self.context)
            # 预览面的 buffer 尺寸必须落在相机支持列表里，否则部分机型
            # （OPPO 实测）createCaptureSession 会直接 onConfigureFailed。
            try:
                sv.getHolder().setFixedSize(480, 640)
            except Exception as error:
                _log("preview fixed size", error)
            tag = self._tv(cap, 10, "#FFFFFFFF")
            tag.setBackground(_rounded(self.context, "#99000000", 6))
            tag.setPadding(_dp(self.context, 5), 0, _dp(self.context, 5), 0)
            cell.addView(sv, FrameLayout.LayoutParams(
                _dp(self.context, 84), _dp(self.context, 112)))
            tag_params = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            tag_params.gravity = Gravity.TOP | Gravity.LEFT
            cell.addView(tag, tag_params)
            cell.setVisibility(8)
            self.lcells[idx] = cell
            if idx == 0:
                self.local_sv = sv
            else:
                self.local_sv1 = sv
            box_params = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            if idx == 0:
                box_params.rightMargin = _dp(self.context, 6)
            local_box.addView(cell, box_params)

        # ---- 悬浮层：顶栏 / 内容 / 底部指标，全部半透明叠在视频上
        overlay = LinearLayout(self.context)
        overlay.setOrientation(LinearLayout.VERTICAL)
        overlay.setPadding(_dp(self.context, 8), self.sb_h + _dp(self.context, 4),
                           _dp(self.context, 8), self.nav_h + _dp(self.context, 4))
        self.overlay = overlay
        root.addView(overlay, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))

        # ---- 顶部单行信息条：永远只有一行，超长中间省略；右侧是设置入口
        bar_row = self._row(True)
        bar = self._tv("", 12, _INK)
        bar.setSingleLine(True)
        bar.setEllipsize(TextUtils.TruncateAt.MIDDLE)
        bar.setPadding(_dp(self.context, 10), _dp(self.context, 6),
                       _dp(self.context, 10), _dp(self.context, 6))
        self.labels["bar"] = bar
        bar_row.addView(bar, self._lp(-1, -2, 1))
        gear = self._tv("设置", 12, _INK)
        gear.setGravity(Gravity.CENTER)
        gear.setPadding(_dp(self.context, 10), _dp(self.context, 6),
                        _dp(self.context, 10), _dp(self.context, 6))
        gear.setOnClickListener(_click_class()(self._on_settings))
        self.labels["gear"] = gear
        bar_row.addView(gear, self._lp(-2, -2, 0, 6, 0, 0, 0))
        overlay.addView(bar_row, self._lp(-1, -2, 0, 0, 0, 0, 6))

        # ---- 中间内容区：待连接区（ScrollView）与悬浮控制条共用一个格子
        content = FrameLayout(self.context)
        overlay.addView(content, self._lp(-1, 0, 1))

        idle = LinearLayout(self.context)
        idle.setOrientation(LinearLayout.VERTICAL)
        self.idle_box = idle

        row = self._row(True)
        editor = EditText(self.context)
        editor.setHint("目标 topic，例如 手机型号_序列号后缀")
        editor.setTextSize(12.0)
        editor.setSingleLine(True)
        editor.setTextColor(_color_arg(_INK))
        editor.setHintTextColor(_color_arg(_MUTED))
        self.editor = editor
        row.addView(editor, self._lp(-1, -2, 1))

        button = Button(self.context)
        button.setText("连接")
        button.setTextSize(12.0)
        button.setOnClickListener(_click_class()(self._on_connect))
        row.addView(button, self._lp(-2, -2, 0, 8, 0, 4, 0))
        idle.addView(row, self._lp(-1, -2, 0, 0, 0, 0, 2))

        hint = self._tv("输入对端 topic 后点连接：本机经 MQTT 问对端端点，再 UDP 直连，对端零操作。", 10, _MUTED)
        idle.addView(hint, self._lp(-1, -2, 0, 2, 0, 0, 8))

        tlab = self._tv("历史 topic", 11, _MUTED)
        idle.addView(tlab, self._lp(-1, -2, 0, 0, 0, 0, 3))
        tbox = LinearLayout(self.context)
        tbox.setOrientation(LinearLayout.VERTICAL)
        self.topic_box = tbox
        idle.addView(tbox, self._lp(-1, -2, 0, 0, 0, 0, 8))

        nlab = self._tv("附近设备", 11, _MUTED)
        self.labels["near"] = nlab
        idle.addView(nlab, self._lp(-1, -2, 0, 0, 0, 0, 3))
        lbox = LinearLayout(self.context)
        lbox.setOrientation(LinearLayout.VERTICAL)
        self.list_box = lbox
        idle.addView(lbox, self._lp(-1, -2, 0, 0, 0, 0, 8))

        # 连接日志：连不上时直接在这里看是哪一步断了（MQTT / 端点 / UDP / 相机）
        loglab = self._tv("连接日志", 11, _MUTED)
        idle.addView(loglab, self._lp(-1, -2, 0, 0, 0, 0, 3))
        log = self._tv("", 10, _MUTED)
        log.setTextIsSelectable(True)
        log.setLineSpacing(0.0, 1.15)
        log.setPadding(_dp(self.context, 8), _dp(self.context, 6),
                       _dp(self.context, 8), _dp(self.context, 6))
        log.setBackground(_rounded(self.context, "#66000000", 8))
        self.labels["connect_log"] = log
        idle.addView(log, self._lp(-1, -2, 0))

        scroll = ScrollView(self.context)
        scroll.addView(idle)
        self.scroll = scroll
        content.addView(scroll, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))

        # 设置面板盖在内容之上：待命页与视频页打开的是同一个面板
        self._build_settings(content)

        self._build_controls(overlay)

        # ---- 底部指标栏：半透明悬浮，视频从下面透出来
        metrics = self._tv("", 11, _MUTED)
        metrics.setTextIsSelectable(False)
        metrics.setShadowLayer(float(_dp(self.context, 1)), 0.0, 1.0,
                               _color_arg("#CC000000"))
        metrics.setPadding(_dp(self.context, 10), _dp(self.context, 8),
                           _dp(self.context, 10), _dp(self.context, 8))
        self.labels["metrics"] = metrics
        overlay.addView(metrics, self._lp(-1, -2, 0, 0, 2, 0, 0))

    # ------------------------------------------------- 悬浮控制条（本机 + 对端）

    def _build_controls(self, overlay):
        """两组悬浮控制条：上排【本机】、下排【对端】。

        控件本身封装在 _Chips 里，待命界面与视频界面共用同一个实例，
        所以外观、配色、点击行为完全一致（不会出现连接前后两种样子）。
        只有发起方手机显示这两组；被叫方一台都不显示（纯被动）。
        """
        self.chips = _Chips(self)
        self.ctrl_box = self.chips.view
        self._chips = self.chips.buttons
        self._rows = self.chips.rows
        self.ctrl_box.setVisibility(0)
        overlay.addView(self.ctrl_box, self._lp(-1, -2, 0, 2, 0, 0, 4))

    def _chip_text(self, who, mode):
        if mode == "audio":
            # 本机这一个按钮兼顾“有声音/静音”两态，不另设静音按钮
            sel = self._peer_sel if who == "peer" else self._local_sel
            return "静音" if bool(sel.get("mute")) else "语音"
        if mode == "torch":
            return "灯"        # 开/关只看高亮，不换字，省得按钮宽度跳
        # 前摄 / 后摄：可以同时选中（同时选中就是双流，不再单设双流按钮）
        return "前摄" if mode == "cam0" else "后摄"

    def _mode_click(self, who, mode):
        # 注意：点击代理(void)=>Void 不传参数，handler 必须是无参函数
        def handler():
            self._apply_mode(who, mode)
        return handler

    def _apply_mode(self, who, mode):
        """点击立刻改高亮（UI 线程直接改 View），再后台让它真正生效。

        语音和摄像头是两件独立的事：语音只切“静音/取消静音”，摄像头只切镜头，
        互不覆盖对方的高亮。前摄与后摄可以同时选中，那就是双流。
        """
        sel = self._peer_sel if who == "peer" else self._local_sel
        if mode == "audio":
            sel["mute"] = not bool(sel.get("mute"))
        elif mode == "torch":
            sel["torch"] = not bool(sel.get("torch"))
        else:
            bit = _MASK_FRONT if mode == "cam0" else _MASK_BACK
            mask = _num(sel.get("mask"), _MASK_FRONT) ^ bit
            sel["mask"] = mask & _MASK_DUAL
            sel["media"] = "video" if (mask & _MASK_DUAL) else "audio"
        state = str((self.snap or {}).get("state") or "idle")
        self._chip_hold = time.time() + 2.0
        self._chip_sig = ""
        self._paint_chips(state)
        if state == "idle":
            return          # 待命只记偏好，建连时带过去
        mute = bool(sel.get("mute"))
        torch_on = bool(sel.get("torch"))
        media, cam, dual = _sel_out(sel.get("mask"))

        def work():
            try:
                if who == "peer":
                    if mode == "audio":
                        res = set_peer_state(mute=mute)
                    elif mode == "torch":
                        res = set_peer_state(torch=torch_on)
                    else:
                        res = set_peer_state(media=media, cam=cam, dual=dual)
                    # 对端执行完会回执整套状态；拿到就立刻用它的真值重绘，
                    # 拿不到（超时）就等下一次自报校正，别一直停在乐观值
                    if (res or {}).get("acked"):
                        self._chip_hold = 0.0
                    else:
                        _toast("对端未回执，稍后自动校正")
                    return
                if mode == "audio":
                    # 只切声音，不重启采集
                    if mute != bool((snapshot() or {}).get("mute")):
                        toggle_mute()
                    return
                if mode == "torch":
                    set_own(torch=torch_on)
                    return
                set_own(media=media, cam=cam, dual=dual)
            except Exception as error:
                _toast("切换失败：%s" % error)

        thread = threading.Thread(target=work, name="rtc-mode")
        thread.setDaemon(True)
        thread.start()

    def _mode_active(self, media, mask, mode):
        if mode == "audio":
            # 语音按钮总是亮的，只用蓝/橙两色区分“有声音/静音”
            return True
        if str(media) != "video":
            return False
        if mode == "cam0":
            return bool(_num(mask) & _MASK_FRONT)
        return bool(_num(mask) & _MASK_BACK)

    def _peer_mode(self, snap):
        """对端的拍摄/声音状态：优先本机刚点的乐观值，其次它对端自报的 ctrl。"""
        sel = self._peer_sel
        mask = sel.get("mask")
        media = sel.get("media")
        if media is None:
            pcam = _num(snap.get("peerCam"), -1)
            pdual = bool(snap.get("peerDual"))
            if pcam >= 0 or pdual:
                media = "video"
                if mask is None:
                    mask = _mask_of(pcam if pcam >= 0 else 0, pdual)
        mute = sel.get("mute")
        if mute is None:
            mute = _num(snap.get("peerMute"), -1) == 1
        return media, _num(mask) & _MASK_DUAL, bool(mute)

    def _sync_chips(self, snap, state):
        """高亮跟随真实状态；点击后 2 秒内先相信本地乐观值，避免闪回。"""
        if time.time() >= self._chip_hold:
            # 灯是硬件开关，待命页也会被 RPC 拨动，所以 idle 也要跟着同步
            self._local_sel["torch"] = bool(snap.get("torch"))
            ptorch = _num(snap.get("peerTorch"), -1)
            if ptorch >= 0:
                self._peer_sel["torch"] = bool(ptorch)
        if state != "idle" and time.time() >= self._chip_hold:
            self._local_sel.update({
                "media": str(snap.get("media") or "video"),
                "mask": _mask_of(snap.get("cam"), snap.get("dual"),
                                 snap.get("media")),
                "mute": bool(snap.get("mute"))})
            pcam = _num(snap.get("peerCam"), -1)
            if pcam >= 0:
                self._peer_sel["mask"] = _mask_of(pcam, snap.get("peerDual"))
            pmute = _num(snap.get("peerMute"), -1)
            if pmute >= 0:
                self._peer_sel["mute"] = bool(pmute)
        self._paint_chips(state)

    def _paint_chips(self, state):
        own = self._local_sel
        peer_media, peer_mask, peer_mute = self._peer_mode(self.snap or {})
        sig = json.dumps([own, self._peer_sel, peer_media, peer_mask,
                          peer_mute, state, self._theme], sort_keys=True,
                         ensure_ascii=False)
        if sig == self._chip_sig:
            return
        self._chip_sig = sig
        # 按钮自己一套透明度（chip），信息条/面板另一套（alpha）
        base = _alpha_hex(self._theme.get("bg"), self._theme.get("chip"))
        fg = str(self._theme.get("fg") or "#FFFFFF")
        for (who, mode), chip in self._chips.items():
            muted = bool(own.get("mute")) if who == "own" else peer_mute
            try:
                if mode == "audio":
                    # 语音/静音两态都高亮：有声音=蓝，静音=橙
                    chip.setText("静音" if muted else "语音")
                    chip.setBackground(_rounded(
                        self.context, _CHIP_MUTE if muted else _CHIP_ON, 8))
                    chip.setTextColor(_color_arg("#FFFFFFFF"))
                    continue
                if who == "own":
                    on = self._mode_active(str(own.get("media") or "video"),
                                           _num(own.get("mask")), mode)
                else:
                    on = self._mode_active(peer_media or "video", peer_mask, mode)
                    if peer_media is None:
                        on = False
                if mode == "torch":
                    # 灯是独立开关，与语音/摄像头互不影响
                    sel = own if who == "own" else self._peer_sel
                    on = bool(sel.get("torch"))
                chip.setText(self._chip_text(who, mode))
                if on:
                    chip.setBackground(_rounded(self.context, _CHIP_ON, 8))
                    chip.setTextColor(_color_arg("#FFFFFFFF"))
                else:
                    chip.setBackground(_rounded(self.context, base, 8))
                    chip.setTextColor(_color_arg(fg))
            except Exception as error:
                _log("chip style", error)

    # ------------------------------------------------------------- 界面设置

    def _build_settings(self, parent):
        """界面设置：背景/按钮透明度都用滑动条无级调节，文字颜色选色块。

        面板挂在悬浮层中央，待命界面与视频界面打开的是同一个面板，
        效果完全一致（以前只有待连接页能调，视频页调不了）。
        """
        from android.view import Gravity
        from android.widget import FrameLayout, SeekBar
        holder = self._row(False)
        holder.setGravity(Gravity.CENTER)
        panel = self._row(False)
        panel.setBackground(_rounded(self.context, "#E6000000", 10))
        panel.setPadding(_dp(self.context, 12), _dp(self.context, 10),
                         _dp(self.context, 12), _dp(self.context, 10))
        panel.setVisibility(8)
        title = self._tv("界面设置", 12, _INK)
        panel.addView(title, self._lp(-1, -2, 0, 0, 0, 0, 6))

        for key, label in (("alpha", "背景"), ("chip", "按钮")):
            row = self._row(True)
            row.setGravity(Gravity.CENTER_VERTICAL)
            row.addView(self._tv(label, 11, _MUTED), self._lp(-2, -2, 0, 0, 0, 6, 0))
            bar = SeekBar(self.context)
            bar.setMax(100)
            bar.setProgress(_num(self._theme.get(key), 70))
            bar.setOnSeekBarChangeListener(_seek_class()(
                lambda percent, _user, name=key: self._set_theme(name, percent)))
            row.addView(bar, self._lp(-1, -2, 1))
            value = self._tv("%d%%" % _num(self._theme.get(key), 70), 11, _MUTED)
            row.addView(value, self._lp(-2, -2, 0, 4, 0, 0, 0))
            self.labels["val" + key] = value
            panel.addView(row, self._lp(-1, -2, 0, 0, 0, 0, 2))

        frow = self._row(True)
        frow.setGravity(Gravity.CENTER_VERTICAL)
        frow.addView(self._tv("文字", 11, _MUTED), self._lp(-2, -2, 0, 0, 0, 6, 0))
        for value, text in _FG_CHOICES:
            chip = self._tv(text, 11, value)
            chip.setGravity(Gravity.CENTER)
            chip.setPadding(_dp(self.context, 12), _dp(self.context, 5),
                            _dp(self.context, 12), _dp(self.context, 5))
            chip.setOnClickListener(_click_class()(
                lambda color=value: self._set_theme("fg", color)))
            frow.addView(chip, self._lp(-2, -2, 0, 0, 0, 4, 0))
            self.labels["fg" + value] = chip
        panel.addView(frow, self._lp(-1, -2, 0, 0, 0, 0, 2))

        close = self._tv("收起", 11, _MUTED)
        close.setGravity(Gravity.RIGHT)
        close.setOnClickListener(_click_class()(self._on_settings))
        panel.addView(close, self._lp(-1, -2, 0, 0, 0, 0, 2))

        self._panel = panel
        holder.addView(panel, FrameLayout.LayoutParams(
            _dp(self.context, 260), -2))
        parent.addView(holder, self._lp(-1, -1, 0))

    def _on_settings(self):
        """点“设置”展开/收起面板：待命页和视频页都能开，同一个面板。"""
        panel = self._panel
        if panel is None:
            return
        self._panel_open = not self._panel_open
        panel.setVisibility(0 if self._panel_open else 8)
        if not self._panel_open:
            _save_theme(self.context, self._theme)   # 收起时补存一次
        self._paint_theme()

    def _set_theme(self, key, value):
        if self._theme.get(key) == value:
            return
        self._theme[key] = value
        self._paint_theme()
        # 滑动条会连续回调，这里节流写盘，松手（收起面板）时再补一次
        now = time.time()
        if now - float(getattr(self, "_theme_saved", 0.0)) > 0.8:
            self._theme_saved = now
            _save_theme(self.context, self._theme)

    def _paint_theme(self):
        """背景/按钮透明度、文字色立刻作用到顶栏、控件与底部指标。"""
        base = _alpha_hex(self._theme.get("bg"), self._theme.get("alpha"))
        fg = str(self._theme.get("fg") or "#FFFFFF")
        for name in ("bar", "gear"):
            view = self.labels.get(name)
            if view is not None:
                view.setBackground(_rounded(self.context, base, 8))
                view.setTextColor(_color_arg(fg))
        metrics = self.labels.get("metrics")
        if metrics is not None:
            metrics.setBackground(_rounded(self.context, base, 10))
            metrics.setTextColor(_color_arg(_MUTED))
        for key in ("alpha", "chip"):
            view = self.labels.get("val" + key)
            if view is not None:
                view.setText("%d%%" % _num(self._theme.get(key), 70))
        for key, view in self.labels.items():
            if not str(key).startswith("fg"):
                continue
            active = str(key) == "fg" + fg
            view.setBackground(_rounded(
                self.context, _CHIP_ON if active else "#00000000", 8))
            view.setTextColor(_color_arg("#FFFFFFFF" if active else fg))
        self._chip_sig = ""
        self._paint_chips(str((self.snap or {}).get("state") or "idle"))

    # ---------------------------------------------------------------- topic

    def _on_connect(self):
        editor = self.editor
        if editor is None:
            return
        try:
            topic = str(editor.getText().toString() or "").strip()
        except Exception as error:
            _log("read topic", error)
            return
        if not topic:
            _toast("请输入目标 topic")
            return
        self._connect(topic)

    def _connect(self, topic):
        """按 topic 直连：记录历史后丢后台线程（MQTT 往返可能几秒）。"""
        topic = str(topic or "").strip()
        if not topic:
            return
        self._remember(topic)
        sel = dict(self._local_sel)
        bar = self.labels.get("bar")
        if bar is not None:
            bar.setText("正在连接 %s …" % topic)

        def work():
            media, cam, dual = _sel_out(sel.get("mask"))
            try:
                result = _connect_by_topic(topic, media, cam, dual)
            except Exception as error:
                _toast("连接异常：%s" % error)
                return
            if not isinstance(result, dict) or not result.get("ok"):
                detail = (result or {}).get("error") or "未知错误"
                _toast("连接失败：%s" % detail)
                return
            # 建连前在待命页选过的静音：等 accept 握手完成后再补上
            if sel.get("mute"):
                time.sleep(1.2)
                try:
                    if not bool((snapshot() or {}).get("mute")):
                        toggle_mute()
                except Exception as error:
                    _log("mute after connect", error)

        thread = threading.Thread(target=work, name="rtc-connect")
        thread.setDaemon(True)
        thread.start()

    def _remember(self, topic):
        topic = str(topic or "").strip()
        if not topic:
            return
        items = [topic] + [item for item in self.topics if item != topic]
        self.topics = items[:_TOPIC_MAX]
        _save_topics(self.context, self.topics)
        self._render_topics()

    def _render_topics(self):
        box = self.topic_box
        if box is None:
            return
        sig = "|".join(self.topics)
        if sig == self.topic_sig:
            return
        self.topic_sig = sig
        from android.text import TextUtils
        from android.view import Gravity
        box.removeAllViews()
        if not self.topics:
            tip = self._tv("还没有历史 topic，输入一次就会自动保存。", 11, _MUTED)
            box.addView(tip, self._lp(-1, -2, 0, 0, 4, 0, 4))
            return
        for topic in self.topics:
            row = self._row(True)
            view = self._tv(topic, 12, _INK)
            view.setSingleLine(True)
            view.setEllipsize(TextUtils.TruncateAt.MIDDLE)
            view.setBackground(_rounded(self.context, _CARD, 10))
            view.setPadding(_dp(self.context, 10), _dp(self.context, 8),
                            _dp(self.context, 10), _dp(self.context, 8))
            view.setOnClickListener(_click_class()(
                lambda value=topic: self._connect(value)))
            row.addView(view, self._lp(-1, -2, 1))
            # 每条后面的 × ：只删这一条历史，不影响其它
            kill = self._tv("×", 14, _MUTED)
            kill.setGravity(Gravity.CENTER)
            kill.setPadding(_dp(self.context, 8), _dp(self.context, 4),
                            _dp(self.context, 8), _dp(self.context, 4))
            kill.setOnClickListener(_click_class()(
                lambda value=topic: self._forget(value)))
            row.addView(kill, self._lp(-2, -2, 0, 8, 0, 0, 0))
            box.addView(row, self._lp(-1, -2, 0, 0, 0, 0, 4))

    def _forget(self, topic):
        """删掉一条历史 topic 并落盘。"""
        items = [item for item in self.topics if item != topic]
        if len(items) == len(self.topics):
            return
        self.topics = items
        _save_topics(self.context, self.topics)
        self.topic_sig = ""
        self._render_topics()

    # ---------------------------------------------------------------- 刷新

    def render(self):
        try:
            snap = snapshot()
        except Exception as error:
            _log("snapshot", error)
            return
        self.snap = snap
        state = str(snap.get("state") or "idle")
        bar = self.labels.get("bar")
        if bar is not None:
            bar.setText(self._bar_text(snap, state))
        metrics = self.labels.get("metrics")
        if metrics is not None:
            metrics.setText(self._metrics_text(snap, state))
        self._render_peers(snap, state)
        self._render_topics()
        self._sync_ctrl(snap, state)
        self._sync_video(snap, state)
        self._sync_log(snap, state)

    def _sync_log(self, snap, state):
        """连接日志：连不上时就能看到断在哪一步（失败那条整段标红）。"""
        view = self.labels.get("connect_log")
        if view is None:
            return
        steps = snap.get("steps") or []
        lines = []
        for item in steps[-8:]:
            line = "%s %s" % ("✓" if item.get("ok", True) else "✗",
                              str(item.get("name") or ""))
            detail = str(item.get("detail") or "")
            if detail:
                line += "：" + detail
            lines.append(line)
        text = "\n".join(lines) if lines else "（还没有连接记录）"
        if text != self._log_text:
            self._log_text = text
            view.setText(text)
        bad = bool(steps) and not bool(steps[-1].get("ok", True))
        try:
            view.setTextColor(_color_arg("#FF8A8A" if bad else _MUTED))
        except Exception:
            pass

    def _sync_ctrl(self, snap, state):
        """控制条显隐：待命与通话都显示同一套控件（发起方），被叫方全不显示。"""
        role = str(snap.get("role") or "")
        show = (state == "idle") or role != "callee"
        try:
            if self.ctrl_box is not None:
                self.ctrl_box.setVisibility(0 if show else 8)
            own = self._rows.get("own")
            if own is not None:
                own.setVisibility(0 if show else 8)
            # 待命时也显示“对端”一行：连之前就能把对端镜头定好，两界面完全一致
            peer = self._rows.get("peer")
            if peer is not None:
                peer.setVisibility(0 if show else 8)
            # 设置入口常显：视频界面也能调透明度/文字色
            gear = self.labels.get("gear")
            if gear is not None:
                gear.setVisibility(0)
        except Exception as error:
            _log("sync ctrl", error)

    def _bar_text(self, snap, state):
        """顶部唯一一行：待命显示本机端点，通话显示目标设备与时长。"""
        peer = snap.get("peer") or {}
        if state == "idle":
            ips = "/".join(snap.get("ips") or []) or "未联网"
            return "待命 · %s · %s · 端口 %s" % (
                snap.get("name") or "xime", ips, snap.get("port") or "-")
        who = str(peer.get("name") or peer.get("ip") or "对方")
        where = "%s:%s" % (peer.get("ip") or "-", peer.get("port") or "-")
        if state == "inviting":
            return "连接中… · %s · %s" % (who, where)
        if state == "ringing":
            return "接入中… · %s · %s" % (who, where)
        media = "视频" if snap.get("media") == "video" else "语音"
        cam = "后摄" if _num(snap.get("cam")) == 1 else "前摄"
        dual = " · 前后" if snap.get("dual") else ""
        return "%s · %s · %s%s%s · %s" % (who, where, media, cam, dual,
                                          _fmt_clock(snap.get("elapsed")))

    def _metrics_text(self, snap, state):
        st = snap.get("stats") or {}
        if not snap.get("listening"):
            return "监听未开启 · 端口 %s" % (snap.get("port") or "-")
        v0 = st.get("video0") or {}
        v1 = st.get("video1") or {}
        enc_ms = _ms(v0.get("encMs"))
        dec_ms = _ms(v0.get("decMs"))
        rtt = _ms(st.get("rttMs"))
        jitter = _ms(st.get("jitterMs"))
        fps, kbps = self._rate_now(v0, v1)
        rxf = _num(st.get("rxFrames"))
        lost = _num(st.get("rxLost"))
        total = rxf + lost
        loss = (100.0 * lost / total) if total else 0.0
        w = v0.get("w") or "?"
        h = v0.get("h") or "?"
        lines = [
            "编码 %s·解码 %s·网络 %s·抖动 %s" % (enc_ms, dec_ms, rtt, jitter),
            "码率 %dkbps·%.0ffps·%sx%s·丢包 %.1f%%" % (int(kbps), fps, w, h, loss),
            "音频 队列%d·欠载%d·溢出%d·收龄%s" % (
                _num(st.get("queue")), _num(st.get("underruns")),
                _num(st.get("drops")), _ms(st.get("audioAgeMs"))),
            "视频 编码丢%d·解码丢%d·收包%d·坏包%d" % (
                _num(v0.get("encErrors")), _num(v0.get("decDrops")), rxf,
                _num(st.get("rxBad"))),
        ]
        if v1 and snap.get("dual"):
            lines.append("前后 后摄 编码%s·解码%s·帧%s" % (
                _ms(v1.get("encMs")), _ms(v1.get("decMs")), v1.get("w") or "?"))
        errs = snap.get("videoError") or {}
        for key in sorted(errs.keys()):
            lines.append("视频%d 错误：%s" % (_num(key), errs.get(key)))
        if st.get("lastError"):
            lines.append(str(st.get("lastError")))
        if state != "active":
            lines.insert(0, "待命 · 端口 %s · 收包 %s · 坏包 %s" % (
                snap.get("port") or "-", _num(st.get("rxPackets")),
                _num(st.get("rxBad"))))
        return "\n".join(lines)

    def _rate_now(self, v0, v1):
        """码率/fps 由编码计数差分算出，端口太密时沿用上一次的值。"""
        frames = _num(v0.get("encFrames")) + _num(v1.get("encFrames"))
        nbytes = _num(v0.get("encBytes")) + _num(v1.get("encBytes"))
        now = time.time()
        prev = self._prev
        if prev.get("t") and frames >= prev.get("f", 0) and nbytes >= prev.get("b", 0):
            dt = now - float(prev["t"])
            if dt >= 0.5:
                self._rate["fps"] = (frames - prev["f"]) / dt
                self._rate["kbps"] = (nbytes - prev["b"]) * 8.0 / dt / 1000.0
                prev.update({"t": now, "f": frames, "b": nbytes})
        else:
            prev.update({"t": now, "f": frames, "b": nbytes})
        return self._rate["fps"], self._rate["kbps"]

    def _render_peers(self, snap, state):
        peers = snap.get("peers") or []
        sig = json.dumps([(p.get("ip"), p.get("port"), p.get("name")) for p in peers],
                         ensure_ascii=False) + "|%s" % state
        if sig == self.peer_sig:
            return
        self.peer_sig = sig
        box = self.list_box
        if box is None:
            return
        box.removeAllViews()
        if not peers:
            tip = self._tv("同一 Wi-Fi 下暂未发现其他设备。", 11, _MUTED)
            box.addView(tip, self._lp(-1, -2, 0, 2, 4, 0, 4))
            return
        for item in peers:
            ip = str(item.get("ip") or "")
            port = int(item.get("port") or 0)
            name = str(item.get("name") or ip)
            view = self._tv("%s  %s:%s" % (name, ip, port), 12, _INK)
            view.setBackground(_rounded(self.context, _CARD, 10))
            view.setPadding(_dp(self.context, 10), _dp(self.context, 8),
                            _dp(self.context, 10), _dp(self.context, 8))
            box.addView(view, self._lp(-1, -2, 0, 0, 0, 0, 4))

    def _sync_video(self, snap, state):
        """视频铺满整屏 + 双流布局 + 控制条显隐 + 把可用 Surface 交给 call 层。"""
        media_video = str(snap.get("media")) == "video"
        state_ok = state in ("active", "inviting", "ringing")
        # 本机推不推视频和要不要看对端画面是两件事：本机切纯语音时对端往往还在
        # 推视频，这时必须照常显示远端画面，否则整屏全黑（“只看对方”是常见用法）。
        peer_media = str(snap.get("peerMedia") or "")
        if peer_media:
            peer_video = peer_media == "video"
        else:
            peer_video = bool(snap.get("peerDual")) or _num(snap.get("peerCam"), -1) >= 0
        show = (media_video or peer_video) and state_ok
        mask = _mask_of(snap.get("cam"), snap.get("dual"), snap.get("media"))
        # 接收侧按“哪一路真的有解码”决定显示槽位：
        # 对端只开后摄时流号是 1，得把 remote1 当主视图全屏，不能只信本机 dual。
        # 远端槽位：本机双流 / 对端自报双流 / 我们刚让对端开的后摄或双流。
        pmask = _num(self._peer_sel.get("mask"), -1)
        if pmask < 0:
            pmask = _mask_of(snap.get("peerCam"), snap.get("peerDual"))
        peer_dual = (pmask == _MASK_DUAL) or bool(snap.get("peerDual"))
        # 兜底：1 号引擎“最近还在解帧”才算对端推了两路。
        # 不能看累计帧数——上一通残留的计数会让单流也摆出第二格黑屏。
        if not peer_dual:
            stats = snap.get("stats") or {}
            last = _num((stats.get("video1") or {}).get("decLastMs"), 0)
            peer_dual = last > 0 and (time.time() * 1000 - last) < 2500
        peer_cam1 = pmask == _MASK_BACK
        # 对端画面摆几格只看“对端推了几路”：本机自己双流不代表对端也双流，
        # 否则本机一开双摄，对端屏幕就多出一格永远黑的画面。
        use1 = show and (peer_dual or peer_cam1)
        solo1 = use1 and not peer_dual
        show0 = show and not solo1
        show1 = use1
        try:
            if self.video_box is not None:
                self.video_box.setVisibility(0 if show else 8)
            if self.scroll is not None:
                self.scroll.setVisibility(0 if state == "idle" else 8)
            if self.idle_box is not None:
                self.idle_box.setVisibility(0 if state == "idle" else 8)
            for idx, alive in ((0, show0), (1, show1)):
                view = self.cells.get(idx)
                if view is None:
                    continue
                view.setVisibility(0 if alive else 8)
                params = view.getLayoutParams()
                if params is not None:
                    params.weight = 1.0 if alive else 0.0
                    view.setLayoutParams(params)
            # 对端画面标识：双流时两格各标前后，单流时按对端实际镜头标
            if peer_dual:
                self._set_tag(self.ptags.get(0), "对端前摄")
                self._set_tag(self.ptags.get(1), "对端后摄")
            elif peer_cam1:
                self._set_tag(self.ptags.get(0), "对端后摄")
                self._set_tag(self.ptags.get(1), "对端后摄")
            else:
                self._set_tag(self.ptags.get(0), "对端前摄")
                self._set_tag(self.ptags.get(1), "对端前摄")
            # 本机小窗预览：单流只露对应一路，前后同时采集时两路并排
            for idx, alive in ((0, show and bool(mask & _MASK_FRONT)),
                               (1, show and bool(mask & _MASK_BACK))):
                cell = self.lcells.get(idx)
                if cell is not None:
                    cell.setVisibility(0 if alive else 8)
        except Exception as error:
            _log("video box", error)
            return
        self._sync_chips(snap, state)
        if not show:
            return
        try:
            p0 = self._surface_of(self.local_sv)
            p1 = self._surface_of(self.local_sv1)
            attach_surfaces(remote0=self._surface_of(self.remote0) if show0 else None,
                            remote1=self._surface_of(self.remote1) if show1 else None,
                            preview=p0, preview1=p1)
        except Exception as error:
            _log("attach_surfaces", error)

    def _set_tag(self, view, text):
        try:
            if view is not None and str(view.getText()) != text:
                view.setText(text)
        except Exception as error:
            _log("tag", error)

    def _surface_of(self, view):
        if view is None:
            return None
        try:
            surface = view.getHolder().getSurface()
            if surface is not None and bool(surface.isValid()):
                return surface
        except Exception as error:
            _log("surface", error)
        return None

    # ---------------------------------------------------------------- 事件

    def _on_key(self, _view, key_code, event):
        """返回键：通话中按一次就挂断（两端一起断）并回上一个界面；
        只有待命页才沿用其它模块的“两秒内连按两次退出”。"""
        try:
            if int(key_code) != 4 or int(event.getAction()) != 0:
                return False
            state = str((self.snap or {}).get("state") or "idle")
            if state != "idle":
                self._end_call()
                return True
            now = time.time()
            if now - self._last_back <= 2.0:
                self.dispose()
                self.context.finish()
            else:
                self._last_back = now
                _toast("再按一次返回退出")
            return True
        except Exception as error:
            _log("key", error)
        return False

    def _end_call(self):
        """挂断并回上一个界面：hangup 会给对端发 bye，两边同时退出通话。"""
        try:
            hangup()
        except Exception as error:
            _log("hangup", error)
        try:
            self.dispose()
        except Exception as error:
            _log("dispose", error)
        try:
            self.context.finish()
        except Exception as error:
            _log("finish", error)

    def refresh(self):
        self.render()

    def dispose(self):
        set_hook(None)
        try:
            detach_surfaces()
        except Exception as error:
            _log("detach_surfaces", error)
        self.root = None
        self.list_box = None
        self.topic_box = None
        self.labels = {}
        self.stack = None
        self.remote0 = None
        self.remote1 = None
        self.cells = {}
        self.ptags = {}
        self.local_sv = None
        self.local_sv1 = None
        self.lcells = {}
        self.local_box = None
        self.editor = None
        self.video_box = None
        self.idle_box = None
        self.overlay = None
        self.ctrl_box = None
        self.chips = None
        self._chips = {}
        self._rows = {}
        self._panel = None
        self.scroll = None


def _color_arg(value):
    """"#RRGGBB" / "#AARRGGBB" -> Android int 颜色。"""
    from android.graphics import Color
    try:
        text = str(value or "").strip()
        if not text:
            return int(Color.WHITE)
        if not text.startswith("#"):
            text = "#" + text
        return int(Color.parseColor(text))
    except Exception:
        return int(Color.WHITE)
