# @pkg 模块：原生界面 _Page：声明式搭 View + 回调转发
from .ac import ANGLE_STEPS, FEATURE_LABELS, FEATURE_ORDER, MODE_BY_NAME, MODE_LABELS, WIND_BY_NAME, WIND_LABELS, build_angle_payload, snap_angle  # @pkg
from .base import _color, _dp, _handler, _log, _toast, time  # @pkg
from .ui import _ACCENT, _BAR_BG, _ENGINE, _INK, _MUTED, _OK, _PAGE_BG, _SOFT, _WARN, _apply_timing, _click_class, _key_class, _rounded, _runnable_class, _seek_class, _touch_class  # @pkg
# @pkg 分隔线（组装时整行剔除）

_TEMP_LONG_PRESS_MS = 500   # 与系统长按阈值接近：短按一步，按住半秒后开始连续变化
_TEMP_REPEAT_MS = 110       # 长按后的初始连发间隔
_TEMP_REPEAT_FAST_MS = 60   # 持续按住后加速
_TEMP_REPEAT_ACCEL_AFTER = 8


class _Page:
    def __init__(self, context):
        self.context = context
        self._closed = False
        self._last_back = 0.0
        self._buttons = {}
        self._repeat_states = []
        self._build()

    # ---------------- 视图
    def _text(self, text, size, color, bold=False):
        from android.widget import TextView
        view = TextView(self.context)
        view.setText(str(text))
        view.setTextSize(float(size))
        view.setTextColor(_color(color))
        if bold:
            try:
                view.setTypeface(None, 1)  # Typeface.BOLD
            except Exception as error:
                _log("typeface", error)
        return view

    def _button(self, text, on_click, fill=_SOFT, fg=_INK, size=14, height=36, radius=10):
        from android.view import Gravity
        from android.widget import LinearLayout
        view = self._text(text, size, fg, True)
        view.setGravity(Gravity.CENTER)
        view.setBackground(_rounded(self.context, fill, radius))
        view.setOnClickListener(_click_class()(on_click))
        view.setClickable(True)
        view.setLayoutParams(LinearLayout.LayoutParams(0, _dp(self.context, height), 1.0))
        return view

    def _temp_button(self, text, delta):
        """温度加减按钮：短按 ±0.5℃；按住 0.5 秒后连续变化并加速，松手只下发最终值。"""
        from android.view import Gravity
        from android.widget import LinearLayout

        context = self.context
        view = self._text(text, 18, _INK, True)
        view.setGravity(Gravity.CENTER)
        view.setBackground(_rounded(context, _SOFT, 10))
        view.setLayoutParams(LinearLayout.LayoutParams(0, _dp(context, 40), 1.0))
        view.setClickable(True)

        state = {
            "pressed": False,
            "holding": False,
            "active": False,
            "start": 0.0,
            "target": 0.0,
            "ticks": 0,
            "long_runnable": None,
            "tick_runnable": None,
        }
        handler = _handler()

        def remove_callbacks():
            for key in ("long_runnable", "tick_runnable"):
                runnable = state.get(key)
                if runnable is not None:
                    try:
                        handler.removeCallbacks(runnable)
                    except Exception as error:
                        _log("temp remove callback", error)
                state[key] = None

        def set_pressed(down):
            try:
                view.setAlpha(0.55 if down else 1.0)
            except Exception as error:
                _log("temp pressed", error)

        def preview(value):
            try:
                label = "%.1f ℃" % float(value)
                self.temp_set_view.setText(label)
                self.temp_view.setText(label)
            except Exception as error:
                _log("temp preview", error)

        def apply_step():
            current = float(state["target"])
            nxt = max(16.0, min(30.0, current + float(delta)))
            if abs(nxt - current) < 1e-6:
                state["active"] = False
                return False
            state["target"] = nxt
            preview(nxt)
            return True

        def schedule_tick(delay):
            runnable = state.get("tick_proxy")
            if runnable is None:
                runnable = _runnable_class()(tick)
                state["tick_proxy"] = runnable
            state["tick_runnable"] = runnable
            handler.postDelayed(runnable, int(delay))

        def tick():
            state["tick_runnable"] = None
            if self._closed or not state["active"] or not state["holding"]:
                return
            if not apply_step():
                return
            state["ticks"] += 1
            delay = (_TEMP_REPEAT_FAST_MS
                     if state["ticks"] >= _TEMP_REPEAT_ACCEL_AFTER
                     else _TEMP_REPEAT_MS)
            try:
                schedule_tick(delay)
            except Exception as error:
                _log("temp repeat", error)
                state["active"] = False

        def start_hold():
            state["long_runnable"] = None
            if self._closed or not state["pressed"]:
                return
            state["holding"] = True
            state["active"] = True
            state["ticks"] = 0
            if not apply_step():
                return
            try:
                schedule_tick(_TEMP_REPEAT_MS)
            except Exception as error:
                _log("temp hold start", error)
                state["active"] = False

        def on_down():
            remove_callbacks()
            state["pressed"] = True
            state["holding"] = False
            state["active"] = False
            state["ticks"] = 0
            state["start"] = float(_ENGINE.snapshot().get("temperature") or 26.0)
            state["target"] = state["start"]
            set_pressed(True)
            proxy = state.get("long_proxy")
            if proxy is None:
                proxy = _runnable_class()(start_hold)
                state["long_proxy"] = proxy
            state["long_runnable"] = proxy
            try:
                handler.postDelayed(proxy, _TEMP_LONG_PRESS_MS)
            except Exception as error:
                _log("temp long press", error)

        def on_up():
            was_holding = state["holding"]
            start = float(state["start"])
            final = float(state["target"])
            state["pressed"] = False
            state["holding"] = False
            state["active"] = False
            remove_callbacks()
            set_pressed(False)
            if was_holding:
                if abs(final - start) > 1e-6:
                    self._send_temp(final)
                else:
                    preview(start)
                return
            target = max(16.0, min(30.0, start + float(delta)))
            if abs(target - start) > 1e-6:
                self._send_temp(target)

        def cancel_hold():
            state["pressed"] = False
            state["holding"] = False
            state["active"] = False
            remove_callbacks()
            set_pressed(False)
            preview(state["start"])

        def cleanup():
            state["pressed"] = False
            state["holding"] = False
            state["active"] = False
            remove_callbacks()
            try:
                view.setAlpha(1.0)
            except Exception:
                pass

        def inside(event):
            try:
                x = float(event.getX())
                y = float(event.getY())
                width = max(1, int(view.getWidth()))
                height = max(1, int(view.getHeight()))
                return 0 <= x < width and 0 <= y < height
            except Exception:
                return True

        def on_touch(_view, event):
            try:
                from android.view import MotionEvent
                action = int(event.getActionMasked())
                if action == int(MotionEvent.ACTION_DOWN):
                    on_down()
                    return True
                if action == int(MotionEvent.ACTION_MOVE):
                    if state["pressed"] and not inside(event):
                        cancel_hold()
                    return True
                if action == int(MotionEvent.ACTION_UP):
                    if state["pressed"]:
                        if inside(event):
                            on_up()
                        else:
                            cancel_hold()
                    return True
                if action == int(MotionEvent.ACTION_CANCEL):
                    if state["pressed"]:
                        cancel_hold()
                    return True
            except Exception as error:
                _log("temp touch", error)
                if state["pressed"]:
                    cancel_hold()
            return True

        state["cleanup"] = cleanup
        self._repeat_states.append(state)
        view.setOnTouchListener(_touch_class()(on_touch))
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

    def _input(self, hint, size=15, weight=1.4):
        """数字输入框（Chaquopy 里直接 new EditText）。"""
        from android.text import InputType
        from android.view import Gravity
        from android.widget import EditText
        from android.widget import LinearLayout
        view = EditText(self.context)
        view.setHint(str(hint))
        view.setTextSize(float(size))
        view.setTextColor(_color(_INK))
        view.setHintTextColor(_color(_MUTED))
        view.setGravity(Gravity.CENTER_VERTICAL)
        view.setSingleLine(True)
        view.setInputType(InputType.TYPE_CLASS_NUMBER)
        view.setBackground(_rounded(self.context, _SOFT, 10))
        view.setPadding(_dp(self.context, 10), _dp(self.context, 4),
                        _dp(self.context, 10), _dp(self.context, 4))
        view.setLayoutParams(LinearLayout.LayoutParams(0, _dp(self.context, 40), weight))
        return view

    def _slider_row(self, text, value, maximum=100, on_commit=None, steps=None):
        """一行滑动条：左侧标签，中间 SeekBar，右侧实时数值。

        传 steps（如固定风向的 5 档）时 SeekBar 的 max 取档位下标，滑到哪就只有
        哪几档、不能无极滑动，右侧显示与回调都用档位实际下发值。
        on_commit 不为空时，松手（onStopTrackingTouch）就带着当前档位回调，用来
        “滑动直接生效”；拖动过程中的 onProgressChanged 只刷新数字，避免拖一次发一串帧。
        返回 (row, seek, value_view)。
        """
        from android.view import Gravity
        from android.widget import LinearLayout, SeekBar
        row = self._row(4)
        label = self._text(text, 12, _MUTED)
        label.setLayoutParams(LinearLayout.LayoutParams(_dp(self.context, 32), -2))
        row.addView(label)
        seek = SeekBar(self.context)
        if steps:
            steps = tuple(int(item) for item in steps)
            seek.setMax(len(steps) - 1)
            index = min(range(len(steps)), key=lambda item: abs(steps[item] - int(value)))
            seek.setProgress(index)
            shown = steps[index]
        else:
            seek.setMax(int(maximum))
            seek.setProgress(int(value))
            shown = int(value)
        seek.setLayoutParams(LinearLayout.LayoutParams(0, _dp(self.context, 34), 1.0))
        row.addView(seek)
        value_view = self._text(str(shown), 14, _INK, True)
        value_view.setGravity(Gravity.CENTER)
        value_view.setMinWidth(_dp(self.context, 40))
        row.addView(value_view)

        def _step_value(progress):
            """SeekBar 进度换成下发值：有档位时取档位值，否则就是进度本身。"""
            if not steps:
                return int(progress)
            return steps[min(max(int(progress), 0), len(steps) - 1)]

        try:
            seek.setOnSeekBarChangeListener(
                _seek_class()(lambda progress: value_view.setText(str(_step_value(progress))),
                              (lambda progress: on_commit(_step_value(progress)))
                              if on_commit is not None else None))
        except Exception as error:
            _log("seek listener", error)
        return row, seek, value_view

    def _sync_angle_bar(self, key, angle, force=False):
        """把设备回报的当前角度写回滑动条位置与右侧数值。

        设备角度变了、或刚点过查询（force）时才写，避免后台状态刷新把用户
        正在拖动的位置拽回去。

        回读值不在 5 档里（最常见是 0：摆风中或从未设过固定角度）时，右侧照实
        显示原值、滑动条位置保持不动。以前用 snap_angle 把 0 吸附成 1 档，看上去
        像“摆风开着 / 停摆之后变成 1 档”，属于错误显示。
        """
        cur = angle.get("cur")
        if cur is None:
            return
        cur = int(cur)
        seen = getattr(self, "_angle_seen", None)
        if seen is None:
            seen = self._angle_seen = {}
        changed = seen.get(key) != cur
        seen[key] = cur
        if not force and not changed:
            return
        bar = self.angle_ud_bar if key == "ud" else self.angle_lr_bar
        view = self.angle_ud_value if key == "ud" else self.angle_lr_value
        try:
            view.setText(str(cur))
            if cur in ANGLE_STEPS:
                bar.setProgress(ANGLE_STEPS.index(cur))
            elif cur <= 0:
                # 设备把固定角度归零（未设置）时把旋钮放回最左，避免数字 0 而旋钮停在旧档位
                bar.setProgress(0)
        except Exception as error:
            _log("angle sync", error)

    def _angle_value_view(self, key):
        return self.angle_ud_value if key == "ud" else self.angle_lr_value

    def _angle_value_text(self, key):
        try:
            return str(self._angle_value_view(key).getText())
        except Exception:
            return ""

    def _set_angle_value(self, key, text):
        """写滑动条右侧数字（摆风时写“摆风”，不再把旧档位当成当前值）。"""
        view = self._angle_value_view(key)
        try:
            if str(view.getText()) != text:
                view.setText(text)
        except Exception as error:
            _log("angle value", error)

    def _build(self):
        from android.view import ViewGroup
        from android.widget import LinearLayout, ScrollView, TextView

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

        # 标题跟随整页滚动（不做悬浮标题栏）
        head_bar = self._row(0)
        head_bar.setPadding(_dp(context, 4), _dp(context, 6), _dp(context, 4), 0)
        head_bar.addView(self._text("美的空调 BLE", 18, _INK, True))
        self.status_chip = self._text("未连接", 12, _MUTED)
        self.status_chip.setGravity(17)
        head_bar.addView(self._spacer(self.status_chip))
        body.addView(head_bar)

        # 扫描卡片
        scan_card = self._card()
        head = self._row(0)
        head.addView(self._text("美的设备", 14, _INK, True))
        self.scan_hint = self._text("", 12, _MUTED)
        head.addView(self._spacer(self.scan_hint))
        scan_card.addView(head)

        row = self._row(8)
        self.btn_scan = self._button("扫描设备", self.on_scan, _ACCENT, "#FFFFFF")
        row.addView(self.btn_scan)
        row.addView(self._button("断开", self.on_disconnect, _SOFT, _INK))
        scan_card.addView(row)

        self.auto_hint = self._text("自动连接：未设置", 11, _MUTED)
        self.auto_hint.setPadding(0, _dp(context, 6), 0, 0)
        scan_card.addView(self.auto_hint)

        self.device_box = LinearLayout(context)
        self.device_box.setOrientation(LinearLayout.VERTICAL)
        self.device_box.setLayoutParams(LinearLayout.LayoutParams(-1, -2))
        scan_card.addView(self.device_box)
        self.device_hint = self._text("点“扫描设备”，右侧 ☆ 记住下次自动连接", 11, _MUTED)
        self.device_hint.setPadding(0, _dp(context, 6), 0, 0)
        scan_card.addView(self.device_hint)
        body.addView(scan_card)

        # 状态卡片
        state_card = self._card()
        state_card.addView(self._text("状态", 14, _INK, True))
        self.temp_view = self._text("-- ℃", 32, _INK, True)
        self.temp_view.setPadding(0, _dp(context, 2), 0, 0)
        state_card.addView(self.temp_view)
        self.detail_view = self._text("未连接设备", 13, _MUTED)
        self.detail_view.setPadding(0, _dp(context, 2), 0, 0)
        state_card.addView(self.detail_view)
        self.sensor_view = self._text("室内 -- · 室外 --", 12, _MUTED)
        state_card.addView(self.sensor_view)
        body.addView(state_card)

        # 控制卡片
        control = self._card()
        control.addView(self._text("控制", 14, _INK, True))

        row = self._row(8)
        self.btn_power = self._button("开机 / 关机", self.on_power, _SOFT, _INK)
        row.addView(self.btn_power)
        self.btn_refresh = self._button("刷新状态", self.on_refresh, _SOFT, _INK)
        row.addView(self.btn_refresh)
        control.addView(row)

        control.addView(self._text("模式", 12, _MUTED))
        row = self._row(4)
        self._mode_buttons = {}
        for name in ("auto", "cool", "dry", "heat", "fan"):
            button = self._button(MODE_LABELS[name], lambda key=name: self.on_mode(key), _SOFT, _INK, 13, 36)
            self._mode_buttons[name] = button
            row.addView(button)
        control.addView(row)

        control.addView(self._text("温度", 12, _MUTED))
        row = self._row(4)
        row.addView(self._temp_button("－", -0.5))
        self.temp_set_view = self._text("-- ℃", 18, _INK, True)
        self.temp_set_view.setGravity(17)
        self.temp_set_view.setLayoutParams(LinearLayout.LayoutParams(0, -2, 1.4))
        row.addView(self.temp_set_view)
        row.addView(self._temp_button("＋", 0.5))
        control.addView(row)

        control.addView(self._text("风速", 12, _MUTED))
        row = self._row(4)
        self._fan_buttons = {}
        for name in ("low", "mid", "high", "auto"):
            button = self._button(WIND_LABELS[name], lambda key=name: self.on_fan(key), _SOFT, _INK, 13, 36)
            self._fan_buttons[name] = button
            row.addView(button)
        control.addView(row)

        control.addView(self._text("摆风", 12, _MUTED))
        row = self._row(4)
        self.btn_swing_ud = self._button("上下摆风", self.on_swing_ud, _SOFT, _INK, 13, 36)
        row.addView(self.btn_swing_ud)
        self.btn_swing_lr = self._button("左右摆风", self.on_swing_lr, _SOFT, _INK, 13, 36)
        row.addView(self.btn_swing_lr)
        control.addView(row)
        body.addView(control)

        # 美居功能卡片：防直吹等属性帧开关 + 0x40 控制帧开关
        feature_card = self._card()
        feature_card.addView(self._text("功能", 14, _INK, True))
        self._feature_buttons = {}
        row = None
        for index, key in enumerate(FEATURE_ORDER):
            if index % 4 == 0:
                row = self._row(6)
                feature_card.addView(row)
            button = self._button(FEATURE_LABELS[key],
                                  lambda name=key: self.on_feature(name), _SOFT, _INK, 12, 34)
            self._feature_buttons[key] = button
            row.addView(button)
        body.addView(feature_card)

        # 固定风向角度卡片（0x09/0x0A 单值下发，0xB1 查询回显）
        angle_card = self._card()
        angle_card.addView(self._text("固定风向角度（设备端）", 14, _INK, True))
        self.angle_view = self._text("未获取到角度回包（点查询角度）", 12, _MUTED)
        self.angle_view.setPadding(0, _dp(context, 4), 0, 0)
        angle_card.addView(self.angle_view)

        self._angle_sync = 0.0
        self._angle_seen = {}
        angle_card.addView(self._text("上下 UD 固定角度（1/25/50/75/100 五档，松手即生效）", 12, _MUTED))
        row, self.angle_ud_bar, self.angle_ud_value = self._slider_row(
            "UD", ANGLE_STEPS[0], 100,
            lambda progress: self._send_angle("ud", progress), steps=ANGLE_STEPS)
        angle_card.addView(row)

        angle_card.addView(self._text("左右 LR 固定角度（1/25/50/75/100 五档，松手即生效）", 12, _MUTED))
        row, self.angle_lr_bar, self.angle_lr_value = self._slider_row(
            "LR", ANGLE_STEPS[0], 100,
            lambda progress: self._send_angle("lr", progress), steps=ANGLE_STEPS)
        angle_card.addView(row)

        row = self._row(1)
        row.addView(self._button("查询角度", self.on_query_angle, _SOFT, _INK, 13, 36))
        angle_card.addView(row)
        body.addView(angle_card)

        # 定时卡片（设备端协议定时：空调自己倒计时）
        timing_card = self._card()
        timing_card.addView(self._text("定时（设备端）", 14, _INK, True))
        self.timing_view = self._text("未设定定时", 12, _MUTED)
        self.timing_view.setPadding(0, _dp(context, 4), 0, 0)
        timing_card.addView(self.timing_view)

        timing_card.addView(self._text("定时关机", 12, _MUTED))
        row = self._row(4)
        for minutes in (30, 60, 120):
            row.addView(self._button("%d 分钟" % minutes,
                                     lambda value=minutes: self.on_timing("off", value),
                                     _SOFT, _INK, 13, 36))
        timing_card.addView(row)

        timing_card.addView(self._text("定时开机", 12, _MUTED))
        row = self._row(4)
        for minutes in (30, 60, 120):
            row.addView(self._button("%d 分钟" % minutes,
                                     lambda value=minutes: self.on_timing("on", value),
                                     _SOFT, _INK, 13, 36))
        timing_card.addView(row)

        row = self._row(8)
        row.addView(self._button("取消定时", lambda: self.on_timing("clear", 0), _SOFT, _INK))
        timing_card.addView(row)

        timing_card.addView(self._text("自定义分钟（1-1440）", 12, _MUTED))
        row = self._row(6)
        self.timing_input = self._input("输入分钟数")
        row.addView(self.timing_input)
        row.addView(self._button("定时关", lambda: self.on_timing_custom("off"), _SOFT, _INK, 13, 36))
        row.addView(self._button("定时开", lambda: self.on_timing_custom("on"), _SOFT, _INK, 13, 36))
        timing_card.addView(row)
        body.addView(timing_card)

        # 日志卡片
        log_card = self._card()
        log_card.addView(self._text("日志", 14, _INK, True))
        self.log_view = self._text("", 11, _MUTED)
        self.log_view.setPadding(0, _dp(context, 4), 0, 0)
        log_card.addView(self.log_view)
        body.addView(log_card)

    # ---------------- 渲染
    def render(self):
        from .auto import _load_auto  # @pkg
        if self._closed:
            return
        try:
            state = _ENGINE.snapshot()
            connection = state["connection"]
            chip = {"idle": "未连接", "connecting": "连接中", "connected": "已连接"}.get(connection, connection)
            self.status_chip.setText(chip)
            self.status_chip.setTextColor(_color(_OK if connection == "connected"
                                                 else (_WARN if connection == "connecting" else _MUTED)))
            if state["devices"]:
                self._render_devices(state["devices"])
            if state["scanning"]:
                self.scan_hint.setText("扫描中… 已发现 %d 台（剩 %d 秒）" % (
                    len(state["devices"]), int(state.get("scan_left") or 0)))
            else:
                self.scan_hint.setText("发现 %d 台" % len(state["devices"]) if state["devices"] else "")
            auto = _load_auto()
            self.auto_hint.setText("自动连接：" + (
                ("%s %s" % (auto.get("name") or "", auto["address"])).strip() if auto else "未设置（点设备 ☆）"))
            if connection == "idle":
                self.temp_view.setText("-- ℃")
                self.detail_view.setText(state["error"] or "未连接设备")
                self.temp_set_view.setText("-- ℃")
            else:
                name = state["device"] or state["address"]
                self.temp_view.setText("%.1f ℃" % float(state["temperature"]))
                self.detail_view.setText("%s · %s · %s" % (
                    "运行中" if state["power"] else "已关机",
                    MODE_LABELS.get(state["mode"], state["mode"]),
                    WIND_LABELS.get(state["fan"], state["fan"])))
                self.temp_set_view.setText("%.1f ℃" % float(state["temperature"]))
                if state["error"]:
                    self.detail_view.setText("%s（%s）" % (name, state["error"]))
            indoor = state["indoor"]
            outdoor = state["outdoor"]
            self.sensor_view.setText("室内 %s · 室外 %s" % (
                "--" if indoor is None else "%.1f℃" % indoor,
                "--" if outdoor is None else "%.1f℃" % outdoor))
            self._highlight(self._mode_buttons, state["mode"])
            self._highlight(self._fan_buttons, state["fan"])
            self.btn_swing_ud.setBackground(_rounded(self.context, _ACCENT if state["up_down"] else _SOFT, 10))
            self.btn_swing_ud.setTextColor(_color("#FFFFFF" if state["up_down"] else _INK))
            self.btn_swing_lr.setBackground(_rounded(self.context, _ACCENT if state["left_right"] else _SOFT, 10))
            self.btn_swing_lr.setTextColor(_color("#FFFFFF" if state["left_right"] else _INK))
            props = state.get("props") or {}
            on_map = {
                "against_cool": bool(props.get("42/00")),
                "auto_against_cool": bool(props.get("26/02")),
                "no_wind_sense": bool(props.get("18/00")),
                "prevent_super_cool": bool(props.get("49/00")),
                "self_clean": bool(props.get("39/00")),
                "sleep": bool(state.get("sleep")),
                "turbo": bool(state.get("turbo")),
                "eco": bool(state.get("eco")),
                "elec_heat": bool(state.get("elec_heat")),
                "natural_wind": bool(state.get("natural_wind")),
                "buzzer": bool(state.get("buzzer", True)),
                "power_save": bool(state.get("power_save")),
            }
            for name, button in (getattr(self, "_feature_buttons", None) or {}).items():
                active = bool(on_map.get(name))
                button.setBackground(_rounded(self.context, _ACCENT if active else _SOFT, 10))
                button.setTextColor(_color("#FFFFFF" if active else _INK))
                if name == "against_cool":
                    # 0x42 是 1/2 两档枚举：按钮上显示回读值，点一下切到另一档
                    showing = props.get("42/00")
                    button.setText("防直吹 %s" % ("?" if showing is None else showing))
            force_sync = time.monotonic() < getattr(self, "_angle_sync", 0.0)
            angle_parts = []
            for key in ("ud", "lr"):
                angle = state.get("angle_" + key) or {}
                swinging = bool(state.get("up_down") if key == "ud" else state.get("left_right"))
                if angle.get("up") is not None and angle.get("down") is not None:
                    angle_parts.append("%s 范围 %s/%s" % (key.upper(), angle.get("up"), angle.get("down")))
                if swinging:
                    # 摆风优先：此时设备回读的固定角度不是真实停位；拖固定角度会先把摆风关掉，
                    # 关掉后下一帧就自然回到“固定角度”。右侧数字改显“摆风”，不再显示旧档位。
                    self._set_angle_value(key, "摆风")
                    current = angle.get("cur")
                    if current is None:
                        angle_parts.append("%s 自动摆风" % key.upper())
                    else:
                        angle_parts.append("%s 当前 %s（自动摆风）" % (key.upper(), int(current)))
                    continue
                if angle.get("cur") is not None:
                    current = int(angle.get("cur"))
                    if current in ANGLE_STEPS:
                        note = "固定角度"
                    elif current == 0:
                        # 停掉摆风后设备把固定角度归零，不回报导风板实际停在哪
                        note = "未设定固定角度"
                    else:
                        note = "非标准档位"
                    angle_parts.append("%s 当前 %s（%s）" % (key.upper(), current, note))
                    # 刚从“摆风”文案回来时强制刷一次，保证数字跟着回读值恢复
                    self._sync_angle_bar(key, angle, force_sync or self._angle_value_text(key) == "摆风")
                elif self._angle_value_text(key) == "摆风":
                    # 摆风已停但没有回读值时，不要把“摆风”留在数字上
                    self._set_angle_value(key, "0")
            hint = " · ".join(angle_parts) if angle_parts else "未获取到角度回包（点查询角度）"
            self.angle_view.setText(hint)
            timing = state.get("timing") or {}
            kind = timing.get("kind") or ""
            if kind == "off":
                self.timing_view.setText("已发送：%d 分钟后关机" % int(timing.get("minutes") or 0))
            elif kind == "on":
                self.timing_view.setText("已发送：%d 分钟后开机" % int(timing.get("minutes") or 0))
            else:
                self.timing_view.setText("未设定定时")
            logs = state.get("logs") or []
            self.log_view.setText("\n".join(logs[-6:]))
        except Exception as error:
            _log("render", error)

    def _highlight(self, buttons, current):
        for key, button in buttons.items():
            active = key == current
            button.setBackground(_rounded(self.context, _ACCENT if active else _SOFT, 10))
            button.setTextColor(_color("#FFFFFF" if active else _INK))

    def _render_devices(self, devices):
        from .auto import _load_auto  # @pkg
        from android.view import Gravity
        from android.widget import LinearLayout
        self.device_box.removeAllViews()
        for item in devices[:8]:
            row = LinearLayout(self.context)
            row.setOrientation(LinearLayout.HORIZONTAL)
            row.setGravity(Gravity.CENTER_VERTICAL)
            params = LinearLayout.LayoutParams(-1, -2)
            params.setMargins(0, _dp(self.context, 8), 0, 0)
            row.setLayoutParams(params)
            title = item["name"] or item["address"]
            label = "%s\n%s · %d dBm · %d 字节" % (title, item["address"], item["rssi"], item["payload_len"])
            text = self._text(label, 12, _INK)
            text.setLayoutParams(LinearLayout.LayoutParams(0, -2, 1.0))
            row.addView(text)
            address = item["address"]
            name = item["name"]
            if item["handshakable"]:
                auto = _load_auto()
                marked = bool(auto and auto.get("address") == str(address).upper())
                star = self._text("★" if marked else "☆", 18, _ACCENT if marked else _MUTED, True)
                star.setGravity(Gravity.CENTER)
                star.setClickable(True)
                star.setPadding(_dp(self.context, 8), _dp(self.context, 4),
                                _dp(self.context, 4), _dp(self.context, 4))
                star.setOnClickListener(_click_class()(
                    lambda addr=address, nm=name: self.on_auto(addr, nm)))
                row.addView(star)
                button = self._text("连接", 12, "#FFFFFF", True)
                button.setGravity(Gravity.CENTER)
                button.setBackground(_rounded(self.context, _ACCENT, 10))
                button.setClickable(True)
                button.setPadding(_dp(self.context, 12), _dp(self.context, 6),
                                  _dp(self.context, 12), _dp(self.context, 6))
                button.setOnClickListener(_click_class()(lambda addr=address: self.on_connect(addr)))
                row.addView(button)
            else:
                row.addView(self._text("广播不完整", 11, _WARN))
            self.device_box.addView(row)
        self.device_hint.setVisibility(8)  # GONE

    # ---------------- 交互
    def on_scan(self):
        from .auto import _start_scan  # @pkg
        _start_scan(self.context)

    def on_disconnect(self):
        _ENGINE.put(("disconnect", None))

    def on_connect(self, address):
        _ENGINE.put(("connect", address))

    def on_auto(self, address, name=""):
        """勾选/取消“下次打开自动连接”，保存到设备 JSON。"""
        from .auto import _load_auto, _save_auto  # @pkg
        auto = _load_auto()
        try:
            if auto and auto.get("address") == str(address).upper():
                _save_auto(None)
                _ENGINE.note("已取消自动连接")
            else:
                _save_auto(address, name)
                _ENGINE.note("下次打开自动连接：%s" % (name or address))
        except Exception as error:
            _log("toggle auto", error)
        self.render()

    def _local(self, key, value):
        """本地乐观更新：按钮/数字立刻跟手，设备回包后仍以状态帧为准。"""
        try:
            _ENGINE.set_local(key, value)
        except Exception as error:
            _log("local state", error)

    def on_power(self):
        state = _ENGINE.snapshot()
        target = not bool(state["power"])
        _ENGINE.request(lambda ac: setattr(ac, "run_status", 1 if target else 0),
                        "开机" if target else "关机")
        self._local("power", target)

    def on_mode(self, name):
        code = MODE_BY_NAME.get(name)
        if code is None:
            return
        _ENGINE.request(lambda ac: setattr(ac, "mode", code), "模式 %s" % MODE_LABELS.get(name, name))
        self._local("mode", name)

    def on_fan(self, name):
        code = WIND_BY_NAME.get(name)
        if code is None:
            return
        _ENGINE.request(lambda ac: setattr(ac, "wind_speed", code), "风速 %s" % WIND_LABELS.get(name, name))
        self._local("fan", name)

    def _send_temp(self, target):
        target = round(float(target) * 2.0) / 2.0
        target = max(16.0, min(30.0, target))

        def mutate(ac):
            ac.temp_set = target
            ac.temp_set2 = target

        _ENGINE.request(mutate, "温度 %.1f" % target)
        self._local("temperature", target)
        try:
            label = "%.1f ℃" % target
            self.temp_set_view.setText(label)
            self.temp_view.setText(label)
        except Exception as error:
            _log("temp view", error)

    def on_temp_delta(self, delta):
        state = _ENGINE.snapshot()
        target = max(16.0, min(30.0, float(state["temperature"]) + float(delta)))
        self._send_temp(target)

    def on_swing_ud(self):
        state = _ENGINE.snapshot()
        target = 0 if state["up_down"] else 1
        lr = 1 if state["left_right"] else 0

        def mutate(ac):
            ac.left_up_down = target
            ac.right_up_down = target
            ac.left_left_right = lr
            ac.right_left_right = lr

        _ENGINE.request(mutate, "上下摆风")
        self._local("up_down", bool(target))

    def on_swing_lr(self):
        state = _ENGINE.snapshot()
        target = 0 if state["left_right"] else 1
        ud = 1 if state["up_down"] else 0

        def mutate(ac):
            ac.left_up_down = ud
            ac.right_up_down = ud
            ac.left_left_right = target
            ac.right_left_right = target

        _ENGINE.request(mutate, "左右摆风")
        self._local("left_right", bool(target))

    def on_feature(self, name):
        """点一个美居功能开关；未连接只提示，不影响主流程。"""
        from .api import _send_feature  # @pkg
        if (_ENGINE.snapshot().get("connection") or "idle") != "connected":
            _toast(self.context, "未连接设备，先点连接空调")
            return
        ok, label = _send_feature(name)
        if not ok:
            _toast(self.context, label)

    def _send_angle(self, kind, value):
        """滑动条松手：下发固定角度（与 RPC wind_angle 共用 api._fixed_angle）。

        该方向正在摆风时，_fixed_angle 先关摆风再写角度，并把摆风状态本地乐观关掉，
        所以上方“上下/左右摆风”按钮会立刻取消选中，角度卡片回到“固定角度”。
        """
        from .api import _fixed_angle  # @pkg
        ok, error = _fixed_angle(kind, value)
        if not ok:
            _toast(self.context, "未连接设备，先点连接空调" if "未连接" in str(error) else str(error))
            return
        _toast(self.context, "%s 固定角度 %d" % (kind.upper(), snap_angle(value)))

    def on_query_angle(self):
        """手动发起角度属性查询（逐个属性发 0xB1；未连接只提示，不动主流程）。"""
        connection = _ENGINE.snapshot().get("connection") or "idle"
        if connection != "connected":
            _ENGINE.note("未连接设备（%s），无法查询角度" % connection)
            _toast(self.context, "未连接设备，先点连接空调")
            return
        self._angle_sync = time.monotonic() + 5.0
        _ENGINE.queue_angle_query()
        _ENGINE.note("已发起角度查询")
        # 数值没变化时界面不会有任何动静，给一条 Toast 让“查询”有可见反馈
        _toast(self.context, "已发起角度查询")

    def on_refresh(self):
        _ENGINE.request(None, "查询")

    def on_timing(self, kind, minutes):
        """设备端定时：kind=off 定时关机 / on 定时开机 / clear 取消，分钟数为相对时间。"""
        minutes = int(minutes or 0)

        def mutate(ac):
            _apply_timing(ac, kind, minutes)

        label = {"off": "%d 分钟后关机" % minutes,
                 "on": "%d 分钟后开机" % minutes}.get(kind, "取消定时")
        _ENGINE.request(mutate, label)

    def on_timing_custom(self, kind):
        """读取自定义分钟输入框，按 kind=off/on 下发设备端定时。"""
        try:
            text = str(self.timing_input.getText().toString() or "").strip()
        except Exception as error:
            _log("timing input", error)
            return
        if not text:
            _toast(self.context, "请输入分钟数")
            return
        try:
            minutes = int(float(text))
        except Exception:
            _toast(self.context, "分钟数不合法")
            return
        if minutes < 1:
            _toast(self.context, "分钟数至少 1")
            return
        if minutes > 1440:
            minutes = 1440
        self.on_timing(kind, minutes)

    # ---------------- 返回键
    def _on_key(self, _view, key_code, event):
        from android.view import KeyEvent
        if int(key_code) != int(KeyEvent.KEYCODE_BACK):
            return False
        if int(event.getAction()) == int(KeyEvent.ACTION_DOWN):
            self.handle_back()
        return True

    def handle_back(self):
        now = time.time()
        if now - self._last_back <= 2.0:
            self.context.finish()
        else:
            self._last_back = now
            _toast(self.context, "再按一次返回退出")

    def dispose(self):
        self._closed = True
        for state in getattr(self, "_repeat_states", []):
            cleanup = state.get("cleanup")
            if cleanup is not None:
                try:
                    cleanup()
                except Exception as error:
                    _log("repeat cleanup", error)
        self._repeat_states = []


def _install_back_handler(context, page):
    try:
        root = page.root
        listener = _key_class()(page._on_key)
        root.setFocusable(True)
        root.setFocusableInTouchMode(True)
        root.setOnKeyListener(listener)
        root.requestFocus()
    except Exception as error:
        _log("install back handler", error)


