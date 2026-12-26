# @pkg 模块：原生界面 _Page：声明式搭 View + 回调转发
from .ac import ANGLE_STEPS, CURVE_FAN, CURVE_OFF, FEATURE_LABELS, FEATURE_ORDER, MODE_BY_NAME, MODE_LABELS, WIND_BY_NAME, WIND_LABELS, build_angle_payload, format_curve_text, parse_curve_text, snap_angle  # @pkg
from .base import _color, _dp, _handler, _log, _toast, time  # @pkg
from .ui import _ACCENT, _BAR_BG, _ENGINE, _INK, _MUTED, _OK, _PAGE_BG, _SOFT, _WARN, _apply_timing, _click_class, _dialog_click_class, _key_class, _rounded, _runnable_class, _seek_class, _text_watch_class, _touch_class  # @pkg
# @pkg 分隔线（组装时整行剔除）

_TEMP_LONG_PRESS_MS = 500   # 与系统长按阈值接近：短按一步，按住半秒后开始连续变化
_TEMP_REPEAT_MS = 110       # 长按后的初始连发间隔
_TEMP_REPEAT_FAST_MS = 60   # 持续按住后加速
_TEMP_REPEAT_ACCEL_AFTER = 8
_CURVE_LONG_PRESS_MS = 600
_CURVE_MIN_ZOOM = 0.12
_CURVE_MAX_ZOOM = 3.0
_DEFAULT_CURVE = [[28, 10], [27, 10], [26, 30]]


def _fmt_seconds(seconds):
    seconds = max(0, int(seconds or 0))
    minutes, sec = divmod(seconds, 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return "%d时%02d分%02d秒" % (hours, minutes, sec)
    return "%d分%02d秒" % (minutes, sec)


def _fmt_temp_label(temp):
    value = float(temp)
    if abs(value - CURVE_OFF) < 1e-6:
        return "关"
    if abs(value - CURVE_FAN) < 1e-6:
        return "风"
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return "%.1f" % value


def _focus_class():
    from android.view import View
    from java import dynamic_proxy

    class FocusProxy(dynamic_proxy(View.OnFocusChangeListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onFocusChange(self, view, has_focus):
            if self.fn is not None:
                try:
                    self.fn(view, bool(has_focus))
                except BaseException as error:
                    _log("focus", error)

    return FocusProxy


class _Page:
    def __init__(self, context):
        self.context = context
        self._closed = False
        self._last_back = 0.0
        self._buttons = {}
        self._repeat_states = []
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._curve_drag_offset = (0.0, 0.0)
        self._curve_long_runnable = None
        self._curve_undo = []
        self._curve_tick_proxy = None
        self._curve_scroll_end_proxy = None
        self._curve_down = (0.0, 0.0)
        self._saved_curves = []
        self._curve_current_name = ""
        self._curve_name_is_default = False
        self._curve_autosave_proxy = None
        self._curve_reveal_proxy = None
        self._curve_zoom = 1.0
        self._curve_pinch_active = False
        self._curve_pinch_start_dist = 0.0
        self._curve_pinch_start_zoom = 1.0
        self._curve_zoom_scroll_proxy = None
        self._curve_zoom_target_x = None
        self._curve_ticker_active = False
        self._curve_last_running = False
        self.scroll = None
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

    # ---------------- 温度曲线
    def _curve_text(self):
        try:
            editable = self.curve_input.getText()
            return editable.toString() if hasattr(editable, "toString") else str(editable)
        except Exception:
            return ""

    def _curve_set_text(self, text):
        self._curve_syncing = True
        try:
            if self._curve_text() != str(text):
                self.curve_input.setText(str(text))
        except Exception as error:
            _log("curve set text", error)
        finally:
            self._curve_syncing = False

    def _curve_content_width(self):
        count = max(1, len(self.curve_segments))
        zoom = max(_CURVE_MIN_ZOOM, min(_CURVE_MAX_ZOOM, float(getattr(self, "_curve_zoom", 1.0))))
        need = _dp(self.context, 42) + count * _dp(self.context, 64) * zoom
        return max(int(self.curve_viewport_w), int(need))

    def _curve_rebuild_canvas(self):
        from android.graphics import Bitmap, Canvas
        from android.widget import FrameLayout as _Frame
        width = self._curve_content_width()
        if getattr(self, "curve_bitmap", None) is None or getattr(self, "curve_w", 0) != width:
            self.curve_w = width
            self.curve_bitmap = Bitmap.createBitmap(self.curve_w, self.curve_h, Bitmap.Config.ARGB_8888)
            self.curve_canvas = Canvas(self.curve_bitmap)
            if getattr(self, "curve_view", None) is not None:
                self.curve_view.setLayoutParams(_Frame.LayoutParams(self.curve_w, self.curve_h))
                self.curve_view.setImageBitmap(self.curve_bitmap)

    def _curve_disallow(self, flag):
        try:
            parent = getattr(self, "curve_scroll", None)
            if parent is not None:
                parent.requestDisallowInterceptTouchEvent(bool(flag))
        except Exception as error:
            _log("curve disallow", error)

    def _curve_pinch_distance(self, event):
        try:
            dx = float(event.getX(0)) - float(event.getX(1))
            dy = float(event.getY(0)) - float(event.getY(1))
            return max(1.0, (dx * dx + dy * dy) ** 0.5)
        except Exception:
            return 1.0

    def _curve_begin_pinch(self, event):
        self._curve_cancel_long()
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._sync_curve_text_from_segments()
        self._curve_pinch_active = True
        self._curve_pinch_start_dist = self._curve_pinch_distance(event)
        self._curve_pinch_start_zoom = float(self._curve_zoom)
        self._curve_disallow(True)
        self._draw_curve()

    def _curve_end_pinch(self):
        if not self._curve_pinch_active:
            return
        self._curve_pinch_active = False
        self._curve_disallow(False)

    def _curve_update_pinch(self, event):
        try:
            distance = self._curve_pinch_distance(event)
            ratio = distance / max(1.0, float(self._curve_pinch_start_dist))
            new_zoom = self._curve_pinch_start_zoom * ratio
            new_zoom = max(_CURVE_MIN_ZOOM, min(_CURVE_MAX_ZOOM, new_zoom))
            if abs(new_zoom - float(self._curve_zoom)) < 0.002:
                return
            old_width = max(1, int(getattr(self, "curve_w", 0) or self._curve_content_width()))
            scroll = self.curve_scroll
            viewport = max(1, int(scroll.getWidth()))
            scroll_x = int(scroll.getScrollX())
            center_frac = (scroll_x + viewport * 0.5) / float(old_width)
            self._curve_zoom = new_zoom
            self._curve_rebuild_canvas()
            self._draw_curve()
            new_width = max(1, int(self.curve_w))
            target = int(center_frac * new_width - viewport * 0.5)
            limit = max(0, new_width - viewport)
            self._curve_zoom_target_x = max(0, min(limit, target))
            self._post_curve_zoom_scroll()
        except Exception as error:
            _log("curve pinch", error)

    def _post_curve_zoom_scroll(self):
        try:
            proxy = getattr(self, "_curve_zoom_scroll_proxy", None)
            if proxy is None:
                proxy = _runnable_class()(self._apply_curve_zoom_scroll)
                self._curve_zoom_scroll_proxy = proxy
            handler = _handler()
            try:
                handler.removeCallbacks(proxy)
            except Exception:
                pass
            handler.postDelayed(proxy, 16)
        except Exception as error:
            _log("curve zoom scroll schedule", error)

    def _apply_curve_zoom_scroll(self):
        try:
            if self._closed:
                return
            target = getattr(self, "_curve_zoom_target_x", None)
            if target is None:
                return
            scroll = self.curve_scroll
            viewport = int(scroll.getWidth())
            width = int(getattr(self, "curve_w", 0))
            limit = max(0, width - viewport)
            scroll.scrollTo(max(0, min(limit, int(target))), 0)
        except Exception as error:
            _log("curve zoom scroll", error)

    def _curve_is_running(self):
        try:
            return bool((_ENGINE.snapshot().get("curve") or {}).get("running"))
        except Exception:
            return False

    def _ensure_curve_tick(self):
        if self._closed or self._curve_tick_proxy is None:
            return
        if not self._curve_is_running():
            self._curve_ticker_active = False
            return
        if self._curve_ticker_active:
            return
        self._curve_ticker_active = True
        self._schedule_curve_tick()

    def _schedule_curve_tick(self):
        if self._closed or self._curve_tick_proxy is None or not self._curve_ticker_active:
            return
        try:
            _handler().postDelayed(self._curve_tick_proxy, 1000)
        except Exception as error:
            _log("curve tick", error)

    def _curve_tick(self):
        if self._closed:
            self._curve_ticker_active = False
            return
        running = self._curve_is_running()
        try:
            self._update_curve_status()
            if running:
                self._draw_curve()
        except Exception as error:
            _log("curve tick update", error)
        if running:
            self._curve_ticker_active = True
            self._schedule_curve_tick()
        else:
            self._curve_ticker_active = False

    def _scroll_curve_end(self):
        if self._closed:
            return
        try:
            from android.view import View
            self.curve_scroll.fullScroll(View.FOCUS_RIGHT)
        except Exception as error:
            _log("curve scroll end run", error)

    def _curve_axis_max(self, total=None):
        if total is None:
            total = sum(float(item[1]) for item in self.curve_segments)
        need = max(10, int(float(total) * 1.25 + 0.999))
        return ((need + 9) // 10) * 10

    def _curve_effective_segments(self):
        result = []
        preview = self._curve_drag_preview
        for pos, item in enumerate(self.curve_segments):
            temp = item[0]
            minutes = float(item[1])
            if preview is not None and pos == self._curve_drag_index:
                temp, minutes = preview[0], float(preview[1])
            result.append((temp, minutes))
        return result

    def _curve_build_xmap(self, layout):
        """按时间比例分配横向宽度，但每段至少保留最小可见宽度，避免短段被圆点完全盖住。"""
        segments = self._curve_effective_segments()
        layout["seg_minutes"] = []
        layout["seg_starts"] = []
        layout["seg_bounds"] = [layout["left"]]
        if not segments:
            return
        span = max(1.0, layout["right"] - layout["left"])
        total = sum(float(m) for _, m in segments)
        used = span * min(0.98, max(0.05, float(total) / max(1.0, layout["max_x"])))
        zoom = max(_CURVE_MIN_ZOOM, min(_CURVE_MAX_ZOOM, float(getattr(self, "_curve_zoom", 1.0))))
        min_w = float(_dp(self.context, 32)) * max(0.5, min(1.0, zoom))
        count = len(segments)
        if min_w * count > used:
            min_w = used / float(count)
        widths = [0.0] * count
        fixed = [False] * count
        remaining = used
        while True:
            free = [i for i in range(count) if not fixed[i]]
            if not free:
                break
            free_minutes = sum(float(segments[i][1]) for i in free)
            if free_minutes <= 0:
                for i in free:
                    widths[i] = min_w
                    fixed[i] = True
                remaining = max(0.0, remaining - min_w * len(free))
                continue
            changed = False
            for i in free:
                raw = remaining * float(segments[i][1]) / free_minutes
                if raw < min_w:
                    widths[i] = min_w
                    fixed[i] = True
                    remaining = max(0.0, remaining - min_w)
                    changed = True
            if not changed:
                for i in free:
                    widths[i] = remaining * float(segments[i][1]) / free_minutes
                    fixed[i] = True
                remaining = 0.0
                break
        bounds = [layout["left"]]
        starts = []
        cum = 0.0
        for index in range(count):
            starts.append(cum)
            cum += float(segments[index][1])
            bounds.append(bounds[-1] + widths[index])
        layout["seg_minutes"] = [float(m) for _, m in segments]
        layout["seg_starts"] = starts
        layout["seg_bounds"] = bounds

    def _curve_layout(self, axis_max=None):
        d = lambda value: _dp(self.context, value)
        left = float(d(34))
        right = float(self.curve_w - d(8))
        layout = {
            "left": left,
            "right": right,
            "y_off": float(d(14)),
            "y_30": float(d(32)),
            "y_16": float(self.curve_h - d(76)),
            "y_fan": float(self.curve_h - d(48)),
            "max_x": float(axis_max if axis_max else self._curve_axis_max()),
        }
        self._curve_build_xmap(layout)
        return layout

    def _curve_x(self, cum, layout):
        bounds = layout.get("seg_bounds") or []
        minutes = layout.get("seg_minutes") or []
        starts = layout.get("seg_starts") or []
        if bounds and minutes and starts and len(bounds) == len(minutes) + 1:
            value = float(cum)
            if value <= 0.0:
                return bounds[0]
            for index, seg_minutes in enumerate(minutes):
                end = starts[index] + seg_minutes
                if value <= end + 1e-9:
                    if seg_minutes <= 0:
                        return bounds[index + 1]
                    frac = max(0.0, min(1.0, (value - starts[index]) / seg_minutes))
                    return bounds[index] + (bounds[index + 1] - bounds[index]) * frac
            return bounds[-1]
        span = max(1.0, layout["right"] - layout["left"])
        return layout["left"] + span * float(cum) / max(1.0, layout["max_x"])

    def _curve_cum_from_x(self, x, layout):
        bounds = layout.get("seg_bounds") or []
        minutes = layout.get("seg_minutes") or []
        starts = layout.get("seg_starts") or []
        if bounds and minutes and starts and len(bounds) == len(minutes) + 1:
            value = max(bounds[0], min(bounds[-1], float(x)))
            for index, seg_minutes in enumerate(minutes):
                if value <= bounds[index + 1] + 1e-9:
                    width = bounds[index + 1] - bounds[index]
                    frac = 0.0 if width <= 0 else max(0.0, min(1.0, (value - bounds[index]) / width))
                    return starts[index] + frac * seg_minutes
            return starts[-1] + minutes[-1]
        span = max(1.0, layout["right"] - layout["left"])
        return (float(x) - layout["left"]) / span * layout["max_x"]

    def _curve_y(self, temp, layout):
        value = float(temp)
        if abs(value - CURVE_OFF) < 1e-6:
            return layout["y_off"]
        if abs(value - CURVE_FAN) < 1e-6:
            return layout["y_fan"]
        value = max(16.0, min(30.0, value))
        ratio = (30.0 - value) / 14.0
        return layout["y_30"] + ratio * (layout["y_16"] - layout["y_30"])

    def _curve_point_xy(self, index, layout):
        cum = 0.0
        for pos, item in enumerate(self.curve_segments):
            temp = item[0]
            minutes = float(item[1])
            preview = self._curve_drag_preview
            if preview is not None and pos == self._curve_drag_index:
                temp, minutes = preview[0], float(preview[1])
            cum += minutes
            if pos == index:
                return self._curve_x(cum, layout), self._curve_y(temp, layout)
        return layout["left"], layout["y_16"]

    def _curve_temp_from_y(self, y, layout):
        """连续映射 y -> 温度（拖动中不吸附，松手才吸附）。"""
        if y <= (layout["y_off"] + layout["y_30"]) / 2.0:
            return float(CURVE_OFF)
        if y >= (layout["y_16"] + layout["y_fan"]) / 2.0:
            return float(CURVE_FAN)
        value = 30.0 - (y - layout["y_30"]) / max(1.0, layout["y_16"] - layout["y_30"]) * 14.0
        return max(16.0, min(30.0, value))

    def _curve_snap_temp(self, temp):
        value = float(temp)
        if abs(value - CURVE_OFF) < 1e-6:
            return CURVE_OFF
        if abs(value - CURVE_FAN) < 1e-6:
            return CURVE_FAN
        value = max(16.0, min(30.0, value))
        snapped = int(value * 2.0 + 0.5) / 2.0
        if abs(snapped - round(snapped)) < 1e-6:
            return int(round(snapped))
        return snapped

    def _curve_effective_items(self, layout):
        items = []
        cum = 0.0
        preview = self._curve_drag_preview
        for pos, item in enumerate(self.curve_segments):
            temp = item[0]
            minutes = float(item[1])
            if preview is not None and pos == self._curve_drag_index:
                temp, minutes = preview[0], float(preview[1])
            cum += minutes
            items.append((temp, cum))
        return items

    def _curve_paint(self):
        if getattr(self, "_curve_paints", None) is None:
            from android.graphics import Paint, Typeface
            align_center = Paint.Align.CENTER
            align_right = Paint.Align.RIGHT
            align_left = Paint.Align.LEFT

            def make(color, stroke=0.0, text_size=0.0, align=None):
                paint = Paint()
                paint.setAntiAlias(True)
                value = int(_color(color))
                # 不能直接 setColor(int)：Python int 会被 Chaquopy 选成 setColor(long) 重载，
                # 把普通 ARGB 当成 ColorLong 解析而抛 Invalid ID。setARGB 没有重载歧义。
                paint.setARGB((value >> 24) & 0xFF, (value >> 16) & 0xFF,
                              (value >> 8) & 0xFF, value & 0xFF)
                if stroke > 0:
                    paint.setStyle(Paint.Style.STROKE)
                    paint.setStrokeWidth(float(_dp(self.context, stroke)))
                    paint.setStrokeCap(Paint.Cap.ROUND)
                if text_size > 0:
                    paint.setTextSize(float(_dp(self.context, text_size)))
                    try:
                        paint.setTypeface(Typeface.DEFAULT_BOLD)
                    except Exception:
                        pass
                if align is not None:
                    paint.setTextAlign(align)
                return paint

            self._curve_paints = {
                "bg": make(_SOFT),
                "grid": make("#E5E7EB", 1.0),
                "axis_text": make(_MUTED, 0.0, 9.0, align_right),
                "x_text": make(_MUTED, 0.0, 9.0, align_center),
                "label": make(_INK, 0.0, 10.0, align_center),
                "label_left": make(_INK, 0.0, 10.0, align_left),
                "off": make("#6B7280", 2.5),
                "fan": make(_OK, 2.5),
                "line": make(_ACCENT, 2.5),
                "off_fill": make("#6B7280"),
                "fan_fill": make(_OK),
                "fill": make(_ACCENT),
                "ring": make("#FFFFFF"),
                "ring_stroke": make(_ACCENT, 2.0),
                "sel": make(_ACCENT, 1.5),
                "run": make("#D93025"),
                "run_ring": make("#FFFFFF"),
                "run_label": make("#D93025", 0.0, 9.0, align_center),
            }
        return self._curve_paints

    def _draw_curve(self):
        try:
            canvas = self.curve_canvas
            paints = self._curve_paint()
            canvas.drawRect(0.0, 0.0, float(self.curve_w), float(self.curve_h), paints["bg"])
            layout = self._curve_layout(self._curve_drag_axis)
            left, right = layout["left"], layout["right"]
            pad = _dp(self.context, 6)
            for temp in range(30, 15, -1):
                y = self._curve_y(temp, layout)
                if temp % 2 == 0:
                    canvas.drawLine(left, y, right, y, paints["grid"])
                canvas.drawText(str(temp), left - pad, y + _dp(self.context, 3), paints["axis_text"])
            canvas.drawText("关", left - pad, layout["y_off"] + _dp(self.context, 3), paints["axis_text"])
            canvas.drawText("风", left - pad, layout["y_fan"] + _dp(self.context, 3), paints["axis_text"])
            items = self._curve_effective_items(layout)
            if not items:
                self.curve_view.invalidate()
                return
            prev_x = left
            prev_y = None
            coords = []
            for item in items:
                temp = float(item[0])
                cum = float(item[1])
                x = self._curve_x(cum, layout)
                y = self._curve_y(temp, layout)
                is_off = abs(temp - CURVE_OFF) < 1e-6
                is_fan = abs(temp - CURVE_FAN) < 1e-6
                key = "off" if is_off else ("fan" if is_fan else "line")
                paint = paints[key]
                if prev_y is not None:
                    canvas.drawLine(prev_x, prev_y, prev_x, y, paint)
                canvas.drawLine(prev_x, y, x, y, paint)
                coords.append((x, y, temp, cum))
                prev_x = x
                prev_y = y
            last_label_x = None
            for index, (x, y, temp, cum) in enumerate(coords):
                is_off = abs(temp - CURVE_OFF) < 1e-6
                is_fan = abs(temp - CURVE_FAN) < 1e-6
                fill_key = "off_fill" if is_off else ("fan_fill" if is_fan else "fill")
                radius = _dp(self.context, 8 if index == self._curve_drag_index else 6)
                canvas.drawCircle(x, y, float(radius + _dp(self.context, 2)), paints["ring"])
                canvas.drawCircle(x, y, float(radius), paints[fill_key])
                if index == self._curve_drag_index:
                    canvas.drawCircle(x, y, float(radius + _dp(self.context, 4)), paints["sel"])
                label_x = max(left + _dp(self.context, 16), min(right - _dp(self.context, 14), x))
                if is_off:
                    canvas.drawText("关机", min(right - _dp(self.context, 24), x + _dp(self.context, 10)),
                                    y + _dp(self.context, 3), paints["label_left"])
                elif is_fan:
                    canvas.drawText("吹风", min(right - _dp(self.context, 24), x + _dp(self.context, 10)),
                                    y + _dp(self.context, 3), paints["label_left"])
                else:
                    show_temp = self._curve_snap_temp(temp) if index == self._curve_drag_index else temp
                    canvas.drawText("%s°" % _fmt_temp_label(show_temp), label_x,
                                    y - _dp(self.context, 10), paints["label"])
                if last_label_x is None or label_x - last_label_x >= _dp(self.context, 30):
                    canvas.drawText("%d分" % int(round(cum)), label_x, self.curve_h - _dp(self.context, 8), paints["x_text"])
                    last_label_x = label_x
            try:
                curve = _ENGINE.snapshot().get("curve") or {}
                if curve.get("running") and curve.get("current_temp") is not None:
                    position_minutes = float(curve.get("position_minutes") or 0.0)
                    run_x = self._curve_x(position_minutes, layout)
                    run_x = max(left, min(right, run_x))
                    run_y = self._curve_y(curve.get("current_temp"), layout)
                    radius = _dp(self.context, 7)
                    canvas.drawCircle(run_x, run_y, float(radius + _dp(self.context, 3)), paints["run_ring"])
                    canvas.drawCircle(run_x, run_y, float(radius), paints["run"])
            except Exception as error:
                _log("draw curve run", error)
            self.curve_view.invalidate()
        except Exception as error:
            _log("draw curve", error)

    def _curve_hit(self, x, y):
        layout = self._curve_layout()
        limit = _dp(self.context, 26) ** 2
        for index in range(len(self.curve_segments) - 1, -1, -1):
            px, py = self._curve_point_xy(index, layout)
            dx = x - px
            dy = y - py
            if dx * dx + dy * dy <= limit:
                return index
        return None

    def _curve_cancel_long(self):
        runnable = self._curve_long_runnable
        self._curve_long_runnable = None
        if runnable is not None:
            try:
                _handler().removeCallbacks(runnable)
            except Exception as error:
                _log("curve cancel long", error)

    def _curve_push_undo(self, limit=20):
        """修改曲线前压一份快照：调整/删除/新建都能用“撤销”回退。"""
        try:
            snapshot = [[float(item[0]), int(item[1])] for item in (self.curve_segments or [])]
            name = str(self._curve_current_name or "")
            stack = self._curve_undo
            if stack and stack[-1][0] == snapshot and stack[-1][1] == name:
                return
            stack.append((snapshot, name))
            if len(stack) > limit:
                del stack[:len(stack) - limit]
        except Exception as error:
            _log("curve undo push", error)

    def _curve_restore(self, segments, name=""):
        self.curve_segments = [[float(item[0]), int(item[1])] for item in segments]
        if name:
            self._curve_current_name = name
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()

    def on_curve_undo(self):
        """撤销上一次调整/删除/新建。"""
        try:
            stack = self._curve_undo
            if not stack:
                _toast(self.context, "没有可撤销的操作")
                return
            segments, name = stack.pop()
            if not segments:
                _toast(self.context, "没有可撤销的操作")
                return
            self._curve_restore(segments, name)
            _toast(self.context, "已撤销")
        except Exception as error:
            _log("curve undo", error)

    def _curve_show_menu(self, index):
        """长按曲线点弹菜单：点“删除这一段”才真删，防止误触直接丢段。"""
        try:
            from android.app import AlertDialog
            from java import jarray
            segments = self.curve_segments
            if not (0 <= index < len(segments)):
                return
            temp, minutes = segments[index]
            labels = jarray("java.lang.String")(1)
            labels[0] = "删除这一段"

            def on_item(dialog, which):
                try:
                    dialog.dismiss()
                except Exception:
                    pass
                if int(which) == 0:
                    self._curve_delete_index(index)

            builder = AlertDialog.Builder(self.context)
            builder.setTitle("第 %d 段：%s · %d 分钟" % (
                index + 1, _fmt_temp_label(temp), int(minutes)))
            builder.setItems(labels, _dialog_click_class()(on_item))
            builder.setNegativeButton("取消", _dialog_click_class()(lambda dialog, which: None))
            builder.show()
        except Exception as error:
            _log("curve menu", error)

    def _curve_delete_index(self, index):
        if len(self.curve_segments) <= 1:
            _toast(self.context, "至少保留一段")
            return
        if not (0 <= index < len(self.curve_segments)):
            return
        self._curve_push_undo()
        del self.curve_segments[index]
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._curve_disallow(False)
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()

    def _curve_schedule_long(self, index):
        self._curve_cancel_long()

        def fire():
            self._curve_long_runnable = None
            if self._closed or self._curve_drag_index != index:
                return
            # 长按不再直接删除：先弹菜单，点“删除”才真删（避免误触丢一段）
            self._curve_drag_index = None
            self._curve_drag_axis = None
            self._curve_drag_preview = None
            self._curve_disallow(False)
            self._draw_curve()
            self._curve_show_menu(index)

        runnable = _runnable_class()(fire)
        self._curve_long_runnable = runnable
        try:
            _handler().postDelayed(runnable, int(_CURVE_LONG_PRESS_MS))
        except Exception as error:
            _log("curve long press", error)
            self._curve_long_runnable = None

    def _curve_touch(self, view, event):
        try:
            from android.view import MotionEvent
            action = int(event.getActionMasked())
            x = float(event.getX())
            y = float(event.getY())
            count = int(event.getPointerCount())
            if count >= 2:
                if action == int(MotionEvent.ACTION_CANCEL):
                    self._curve_end_pinch()
                    return True
                if not self._curve_pinch_active:
                    self._curve_begin_pinch(event)
                    return True
                if action == int(MotionEvent.ACTION_MOVE):
                    self._curve_update_pinch(event)
                return True
            if self._curve_pinch_active:
                if action in (int(MotionEvent.ACTION_UP), int(MotionEvent.ACTION_CANCEL)):
                    self._curve_end_pinch()
                return True
            if action == int(MotionEvent.ACTION_DOWN):
                index = self._curve_hit(x, y)
                if index is None:
                    return False
                layout = self._curve_layout()
                px, py = self._curve_point_xy(index, layout)
                self._curve_cancel_long()
                self._curve_drag_index = index
                self._curve_drag_axis = self._curve_axis_max()
                self._curve_drag_offset = (x - px, y - py)
                item = self.curve_segments[index]
                self._curve_drag_preview = [float(item[0]), float(item[1])]
                self._curve_down = (x, y)
                self._curve_disallow(True)
                self._curve_schedule_long(index)
                self._draw_curve()
                return True
            if action == int(MotionEvent.ACTION_MOVE):
                if self._curve_drag_index is None:
                    return False
                dx = abs(x - self._curve_down[0])
                dy = abs(y - self._curve_down[1])
                if dx > _dp(self.context, 4) or dy > _dp(self.context, 4):
                    self._curve_cancel_long()
                self._curve_update_preview(x, y)
                return True
            if action in (int(MotionEvent.ACTION_UP), int(MotionEvent.ACTION_CANCEL)):
                self._curve_disallow(False)
                if self._curve_drag_index is None:
                    self._curve_drag_preview = None
                    return False
                self._curve_cancel_long()
                if action == int(MotionEvent.ACTION_UP):
                    self._curve_commit_drag()
                else:
                    self._curve_drag_index = None
                    self._curve_drag_axis = None
                    self._curve_drag_preview = None
                    self._draw_curve()
                return True
        except Exception as error:
            _log("curve touch", error)
        return False

    def _curve_scroll_touch(self, view, event):
        try:
            from android.view import MotionEvent
            action = int(event.getActionMasked())
            count = int(event.getPointerCount())
            if action == int(MotionEvent.ACTION_DOWN):
                return False
            if count >= 2:
                if action == int(MotionEvent.ACTION_CANCEL):
                    self._curve_end_pinch()
                    return True
                if not self._curve_pinch_active:
                    self._curve_begin_pinch(event)
                    return True
                if action == int(MotionEvent.ACTION_MOVE):
                    self._curve_update_pinch(event)
                return True
            if self._curve_pinch_active:
                if action in (int(MotionEvent.ACTION_UP), int(MotionEvent.ACTION_CANCEL)):
                    self._curve_end_pinch()
                return True
        except Exception as error:
            _log("curve scroll touch", error)
        return False

    def _curve_update_preview(self, x, y):
        index = self._curve_drag_index
        if index is None or not (0 <= index < len(self.curve_segments)):
            return
        layout = self._curve_layout(self._curve_drag_axis)
        adj_x = x - self._curve_drag_offset[0]
        adj_y = y - self._curve_drag_offset[1]
        temp = self._curve_temp_from_y(adj_y, layout)
        prev = sum(float(item[1]) for item in self.curve_segments[:index])
        span = max(1.0, layout["right"] - layout["left"])
        cum = self._curve_cum_from_x(adj_x, layout)
        bounds = layout.get("seg_bounds") or []
        if bounds and adj_x > bounds[-1] + 1.0:
            # 手指越过已绘制末端（最后一段要能拖到 99 分钟）：按坐标轴线性外推，
            # 不够长就把坐标轴放大，否则拖动会被当前总时长卡死。
            axis = max(float(layout["max_x"]), 1.0)
            cum = (adj_x - layout["left"]) / span * axis
            need = prev + max(1.0, min(99.0, cum - prev))
            if need > axis * 0.96:
                self._curve_drag_axis = int(((need * 1.05) + 9) // 10) * 10
                layout = self._curve_layout(self._curve_drag_axis)
                span = max(1.0, layout["right"] - layout["left"])
                cum = (adj_x - layout["left"]) / span * layout["max_x"]
        max_duration = max(1.0, min(99.0, layout["max_x"] - prev))
        duration = max(1.0, min(max_duration, cum - prev))
        preview = self._curve_drag_preview
        if preview is None:
            preview = [float(self.curve_segments[index][0]), float(self.curve_segments[index][1])]
            self._curve_drag_preview = preview
        if abs(preview[0] - temp) < 1e-4 and abs(preview[1] - duration) < 1e-4:
            return
        preview[0] = temp
        preview[1] = duration
        # 拖动过程中同步刷新下方数值框（按 0.5℃/整数分钟预览）
        try:
            snap_temp = self._curve_snap_temp(temp)
            snap_minutes = max(1, min(99, int(duration + 0.5)))
            preview_segments = []
            for pos, item in enumerate(self.curve_segments):
                if pos == index:
                    preview_segments.append([snap_temp, snap_minutes])
                else:
                    preview_segments.append([item[0], int(item[1])])
            self._curve_set_text(format_curve_text(preview_segments))
        except Exception as error:
            _log("curve preview text", error)
        self._draw_curve()

    def _curve_commit_drag(self):
        index = self._curve_drag_index
        preview = self._curve_drag_preview
        if index is not None and preview is not None and 0 <= index < len(self.curve_segments):
            temp = self._curve_snap_temp(preview[0])
            minutes = max(1, min(99, int(float(preview[1]) + 0.5)))
            old = self.curve_segments[index]
            if int(old[1]) != minutes or abs(float(old[0]) - float(temp)) > 1e-6:
                self._curve_push_undo()
                self.curve_segments[index] = [temp, minutes]
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()

    def _sync_curve_text_from_segments(self):
        self._curve_set_text(format_curve_text(self.curve_segments))

    def _curve_push_live_update(self):
        try:
            curve = _ENGINE.snapshot().get("curve") or {}
            if curve.get("running") and self.curve_segments:
                segments = [[float(item[0]), int(item[1])] for item in self.curve_segments]
                _ENGINE.update_curve(segments)
        except Exception as error:
            _log("curve live update", error)

    def _on_curve_text(self, text):
        if self._curve_syncing:
            return
        try:
            text = str(text or "")
            if not text.strip():
                return
            segments, _error = parse_curve_text(text)
            if not segments:
                return
            changed = format_curve_text(self.curve_segments) != format_curve_text(segments)
            if changed:
                self._curve_push_undo()
            self.curve_segments = segments
            self._curve_rebuild_canvas()
            if changed:
                self._update_curve_status()
                self._curve_schedule_autosave()
                self._curve_push_live_update()
                self._draw_curve()
            desired = format_curve_text(segments)
            if desired != text:
                try:
                    sel = int(self.curve_input.getSelectionStart())
                except Exception:
                    sel = len(text)
                content_before = sum(1 for ch in text[:max(0, sel)] if not ch.isspace())
                self._curve_syncing = True
                try:
                    self.curve_input.setText(desired)
                    seen = 0
                    pos = len(desired)
                    if content_before <= 0:
                        pos = 0
                    else:
                        for index, ch in enumerate(desired):
                            if not ch.isspace():
                                seen += 1
                                if seen == content_before:
                                    pos = index + 1
                                    break
                    self.curve_input.setSelection(min(len(desired), max(0, pos)))
                finally:
                    self._curve_syncing = False
        except Exception as error:
            _log("curve text", error)

    def _update_curve_status(self):
        try:
            curve = _ENGINE.snapshot().get("curve") or {}
            running = bool(curve.get("running"))
            if running:
                index = max(1, int(curve.get("index") or 0))
                count = int(curve.get("count") or 0)
                seg_total = int(curve.get("segment_seconds") or 0)
                if seg_total > 0:
                    seg_elapsed = max(0, int(curve.get("segment_elapsed") or 0))
                    seg_remaining = max(0, int(curve.get("segment_remaining") or (seg_total - seg_elapsed)))
                    total_remaining = max(0, int(curve.get("total_remaining") or 0))
                    text = "曲线运行中 %d/%d · 本段已过 %s · 本段剩 %s · 总剩 %s" % (
                        index, count, _fmt_seconds(seg_elapsed),
                        _fmt_seconds(seg_remaining), _fmt_seconds(total_remaining))
                else:
                    text = "曲线运行中 %d/%d · 准备中" % (index, count)
                color = _OK
            else:
                total = sum(int(item[1]) for item in self.curve_segments)
                text = "曲线未运行（共 %d 段，%d 分钟）" % (len(self.curve_segments), total)
                color = _MUTED
            self.curve_status.setText(text)
            self.curve_status.setTextColor(_color(color))
            if running:
                self._ensure_curve_tick()
                if not self._curve_last_running:
                    self._curve_last_running = True
                    self._draw_curve()
            elif self._curve_last_running:
                self._curve_last_running = False
                self._curve_ticker_active = False
                self._draw_curve()
        except Exception as error:
            _log("curve status", error)

    def _curve_store_path(self):
        try:
            import os
            base = self.context.getFilesDir().getAbsolutePath()
            return os.path.join(base, "midea_curves.json")
        except Exception as error:
            _log("curve store path", error)
            return None

    def _curve_load_store(self):
        self._saved_curves = []
        try:
            import json, os
            path = self._curve_store_path()
            if not path or not os.path.isfile(path):
                return
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            items = data.get("items") if isinstance(data, dict) else data
            saved = []
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                text_value = str(item.get("text") or "").strip()
                if name and text_value:
                    saved.append({"name": name, "text": text_value})
            self._saved_curves = saved
            current = data.get("current") if isinstance(data, dict) else None
            if isinstance(current, dict):
                segments, _error = parse_curve_text(current.get("text") or "")
                if segments:
                    self.curve_segments = segments
                    name = str(current.get("name") or "").strip()
                    self._curve_current_name = name
                    self._curve_name_is_default = (name == format_curve_text(segments))
        except Exception as error:
            _log("curve load store", error)

    def _curve_write_store(self):
        try:
            import json
            path = self._curve_store_path()
            if not path:
                return False
            payload = {
                "items": self._saved_curves,
                "current": {
                    "name": self._curve_current_name,
                    "text": format_curve_text(self.curve_segments),
                },
            }
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            return True
        except Exception as error:
            _log("curve write store", error)
            return False

    def _curve_schedule_autosave(self, delay=500):
        if self._closed:
            return
        try:
            if self._curve_autosave_proxy is None:
                self._curve_autosave_proxy = _runnable_class()(self._curve_autosave_now)
            handler = _handler()
            handler.removeCallbacks(self._curve_autosave_proxy)
            handler.postDelayed(self._curve_autosave_proxy, int(delay))
        except Exception as error:
            _log("curve autosave schedule", error)

    def _curve_autosave_now(self):
        try:
            text_value = format_curve_text(self.curve_segments)
            if not text_value:
                return
            name = str(self._curve_current_name or "").strip()
            is_default_name = bool(self._curve_name_is_default or not name or name == text_value)
            if is_default_name:
                new_name = text_value
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if name and name != new_name and item_name == name:
                        continue
                    if item_name == new_name:
                        if not placed:
                            kept.append({"name": new_name, "text": text_value})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": new_name, "text": text_value})
                self._saved_curves = kept
                self._curve_current_name = new_name
                self._curve_name_is_default = True
            else:
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if item_name == name:
                        if not placed:
                            kept.append({"name": name, "text": text_value})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": name, "text": text_value})
                self._saved_curves = kept
                self._curve_name_is_default = False
            self._curve_write_store()
        except Exception as error:
            _log("curve autosave", error)

    def _curve_ask_name(self, title, default_name, on_confirm):
        try:
            from android.app import AlertDialog
            from android.widget import EditText
            context = self.context
            edit = EditText(context)
            edit.setSingleLine(True)
            edit.setTextColor(_color(_INK))
            edit.setTextSize(15.0)
            edit.setHint("不填则用数值框内容作为名字")
            edit.setHintTextColor(_color(_MUTED))
            if default_name:
                edit.setText(str(default_name))
                try:
                    edit.setSelection(len(str(default_name)))
                except Exception:
                    pass
            builder = AlertDialog.Builder(context)
            builder.setTitle(str(title))
            builder.setView(edit)
            builder.setPositiveButton("确定", _dialog_click_class()(
                lambda dialog, which: on_confirm(str(edit.getText().toString()))))
            builder.setNegativeButton("取消", _dialog_click_class()(lambda dialog, which: None))
            builder.show()
        except Exception as error:
            _log("curve dialog", error)

    def on_curve_new(self):
        try:
            self._curve_autosave_now()
            template = [[float(item[0]), int(item[1])] for item in _DEFAULT_CURVE]
            template_text = format_curve_text(template)
            existing_names = set(str(item.get("name") or "") for item in self._saved_curves)
            if template_text and template_text not in existing_names:
                default_name = template_text
            else:
                index = 1
                default_name = "新曲线%d" % index
                while default_name in existing_names:
                    index += 1
                    default_name = "新曲线%d" % index

            def confirm(name):
                name = str(name or "").strip() or default_name
                if not name:
                    return
                new_segments = [[float(item[0]), int(item[1])] for item in _DEFAULT_CURVE]
                new_text = format_curve_text(new_segments)
                self._curve_push_undo()
                self.curve_segments = new_segments
                self._curve_current_name = name
                self._curve_name_is_default = (name == new_text)
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if item_name == name:
                        if not placed:
                            kept.append({"name": name, "text": new_text})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": name, "text": new_text})
                self._saved_curves = kept
                self._curve_write_store()
                self._curve_rebuild_canvas()
                self._sync_curve_text_from_segments()
                self._update_curve_status()
                self._curve_push_live_update()
                self._draw_curve()
                try:
                    self.curve_scroll.scrollTo(0, 0)
                except Exception:
                    pass
                _toast(self.context, "已新增曲线：%s" % name)

            self._curve_ask_name("新增曲线（重名会覆盖）", default_name, confirm)
        except Exception as error:
            _log("curve new", error)

    def on_curve_save(self):
        try:
            if not self.curve_segments:
                _toast(self.context, "曲线为空")
                return
            self._curve_autosave_now()
            text_value = format_curve_text(self.curve_segments)
            if self._curve_current_name and not self._curve_name_is_default:
                default_name = self._curve_current_name
            else:
                default_name = text_value

            def confirm(name):
                name = str(name or "").strip() or text_value
                if not name:
                    _toast(self.context, "曲线为空")
                    return
                old_name = self._curve_current_name
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if old_name and old_name != name and item_name == old_name:
                        continue
                    if item_name == name:
                        if not placed:
                            kept.append({"name": name, "text": text_value})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": name, "text": text_value})
                self._saved_curves = kept
                self._curve_current_name = name
                self._curve_name_is_default = (name == text_value)
                self._curve_write_store()
                _toast(self.context, "已保存曲线：%s" % name)

            self._curve_ask_name("保存曲线（重名会覆盖）", default_name, confirm)
        except Exception as error:
            _log("curve save", error)

    def on_curve_list(self):
        try:
            self._curve_autosave_now()
            if not self._saved_curves:
                _toast(self.context, "还没有保存的曲线")
                return
            from android.app import AlertDialog
            current_text = format_curve_text(self.curve_segments)
            snapshot = _ENGINE.snapshot().get("curve") or {}
            running_text = ""
            if snapshot.get("running"):
                running_text = format_curve_text(snapshot.get("segments") or [])
            entries = []
            for idx, item in enumerate(self._saved_curves):
                entries.append({
                    "name": str(item.get("name") or ""),
                    "text": str(item.get("text") or "").strip(),
                    "saved_index": idx,
                })
            if running_text and not any(entry["text"] == running_text for entry in entries):
                entries.append({"name": running_text, "text": running_text, "saved_index": -1})
            labels = []
            for entry in entries:
                name = entry["name"]
                text_value = entry["text"]
                prefix = ""
                if text_value == current_text:
                    prefix += "(当前)"
                if running_text and text_value == running_text:
                    prefix += "(运行)"
                if name == text_value or not text_value:
                    label = prefix + name
                else:
                    preview = text_value if len(text_value) <= 18 else text_value[:18] + "…"
                    label = "%s%s  %s" % (prefix, name, preview)
                labels.append(label)

            from android.widget import LinearLayout as _ListLayout, ScrollView, TextView
            from android.view import View
            context = self.context
            box = _ListLayout(context)
            box.setOrientation(_ListLayout.VERTICAL)
            box.setPadding(_dp(context, 6), _dp(context, 2), _dp(context, 6), _dp(context, 2))
            holder = {"dialog": None}

            def choose(idx):
                dialog = holder.get("dialog")
                if dialog is not None:
                    try:
                        dialog.dismiss()
                    except Exception:
                        pass
                if not (0 <= idx < len(entries)):
                    return
                entry = entries[idx]
                name = entry["name"]
                text_value = entry["text"]
                segments, error = parse_curve_text(text_value)
                if not segments:
                    _toast(self.context, "曲线数据无效：%s" % (error or ""))
                    return
                self.curve_segments = segments
                self._curve_current_name = name
                canonical = format_curve_text(segments)
                self._curve_name_is_default = (name == canonical)
                self._curve_rebuild_canvas()
                self._curve_set_text(canonical)
                self._update_curve_status()
                self._curve_schedule_autosave()
                self._curve_push_live_update()
                self._draw_curve()
                _toast(self.context, "已恢复曲线：%s" % name)

            for idx, label in enumerate(labels):
                row = TextView(context)
                row.setText(label)
                row.setTextSize(14.0)
                row.setTextColor(_color(_INK))
                row.setPadding(_dp(context, 12), _dp(context, 12), _dp(context, 12), _dp(context, 12))
                row.setBackground(_rounded(context, _SOFT, 8))
                row.setClickable(True)
                row.setOnClickListener(_click_class()(lambda i=idx: choose(i)))
                params = _ListLayout.LayoutParams(-1, -2)
                if idx < len(labels) - 1:
                    params.setMargins(0, 0, 0, _dp(context, 6))
                box.addView(row, params)

            scroller = ScrollView(context)
            scroller.addView(box)
            builder = AlertDialog.Builder(context)
            builder.setTitle("曲线列表（点选恢复）")
            builder.setView(scroller)
            builder.setNegativeButton("取消", _dialog_click_class()(lambda dialog, which: None))
            dialog = builder.create()
            holder["dialog"] = dialog
            dialog.show()
        except Exception as error:
            _log("curve list", error)

    def on_curve_rename(self):
        try:
            self._curve_autosave_now()
            name = self._curve_current_name
            if not name:
                _toast(self.context, "请先在曲线列表选择要重命名的曲线")
                return

            def confirm(new_name):
                new_name = str(new_name or "").strip() or format_curve_text(self.curve_segments)
                if not new_name:
                    return
                old_name = self._curve_current_name
                text_value = format_curve_text(self.curve_segments)
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if item_name == old_name and old_name != new_name:
                        continue
                    if item_name == new_name:
                        if not placed:
                            kept.append({"name": new_name, "text": text_value})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": new_name, "text": text_value})
                self._saved_curves = kept
                self._curve_current_name = new_name
                self._curve_name_is_default = (new_name == text_value)
                self._curve_write_store()
                _toast(self.context, "已重命名为：%s" % new_name)

            self._curve_ask_name("重命名曲线", name, confirm)
        except Exception as error:
            _log("curve rename", error)

    def on_curve_add(self):
        last = self.curve_segments[-1] if self.curve_segments else [26, 10]
        try:
            temp = float(last[0])
        except Exception:
            temp = 26.0
        if abs(temp - CURVE_OFF) < 1e-6 or abs(temp - CURVE_FAN) < 1e-6:
            temp = 26.0
        self._curve_push_undo()
        self.curve_segments.append([temp, 10])
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()
        try:
            proxy = getattr(self, "_curve_scroll_end_proxy", None)
            if proxy is None:
                proxy = _runnable_class()(self._scroll_curve_end)
                self._curve_scroll_end_proxy = proxy
            _handler().postDelayed(proxy, 60)
        except Exception as error:
            _log("curve scroll end", error)

    def on_curve_del(self):
        if len(self.curve_segments) <= 1:
            _toast(self.context, "至少保留一段")
            return
        self._curve_push_undo()
        self.curve_segments.pop()
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()

    def on_curve_start(self):
        segments = [[float(item[0]), int(item[1])] for item in self.curve_segments]
        if not segments:
            _toast(self.context, "曲线为空")
            return
        self._curve_autosave_now()
        if not _ENGINE.start_curve(segments):
            error = _ENGINE.snapshot().get("error") or "启动失败"
            _toast(self.context, "启动失败：%s" % error)
            return
        _toast(self.context, "曲线已启动")
        self._update_curve_status()
        self._draw_curve()

    def on_curve_stop(self):
        active = _ENGINE.stop_curve("已停止温度曲线")
        _toast(self.context, "已停止曲线" if active else "曲线未在运行")
        self._update_curve_status()
        self._draw_curve()

    def _pad_for_ime(self, root):
        """Android 15 强制 edge-to-edge 后 adjustResize 失效，监听 WindowInsets 让出键盘高度。"""
        try:
            from android.os import Build
            if int(Build.VERSION.SDK_INT) < 35:
                return
            from android.view import View, WindowInsets
            from java import dynamic_proxy

            page = self
            ime_type = WindowInsets.Type.ime()
            nav_type = WindowInsets.Type.navigationBars()
            status_type = WindowInsets.Type.statusBars()

            class OnInsetsProxy(dynamic_proxy(View.OnApplyWindowInsetsListener)):
                def __init__(self, fn=None):
                    super().__init__()
                    self.fn = fn

                def onApplyWindowInsets(self, view, insets):
                    if self.fn is not None:
                        try:
                            self.fn(view, insets)
                        except BaseException as error:
                            _log("insets", error)
                    return insets

            def apply_insets(view, insets):
                ime = int(insets.getInsets(ime_type).bottom)
                nav = int(insets.getInsets(nav_type).bottom)
                status = int(insets.getInsets(status_type).top)
                view.setPadding(0, status, 0, max(ime, nav))
                if ime > 0:
                    page._reveal_curve_input(220)

            root.setOnApplyWindowInsetsListener(OnInsetsProxy(apply_insets))
            root.requestApplyInsets()
        except Exception as error:
            _log("pad for ime", error)

    def _on_curve_input_focus(self, view, has_focus):
        if has_focus:
            self._reveal_curve_input(260)

    def _reveal_curve_input(self, delay=220):
        try:
            proxy = getattr(self, "_curve_reveal_proxy", None)
            if proxy is None:
                proxy = _runnable_class()(self._reveal_curve_input_now)
                self._curve_reveal_proxy = proxy
            handler = _handler()
            try:
                handler.removeCallbacks(proxy)
            except Exception:
                pass
            handler.postDelayed(proxy, int(delay))
        except Exception as error:
            _log("curve reveal schedule", error)

    def _reveal_curve_input_now(self):
        try:
            if self._closed:
                return
            view = getattr(self, "curve_input", None)
            scroll = getattr(self, "scroll", None)
            if view is None or scroll is None or not view.hasFocus():
                return
            loc = [0, 0]
            view.getLocationInWindow(loc)
            scroll_loc = [0, 0]
            scroll.getLocationInWindow(scroll_loc)
            top = int(loc[1])
            bottom = top + int(view.getHeight())
            visible_top = int(scroll_loc[1]) + _dp(self.context, 12)
            visible_bottom = int(scroll_loc[1]) + int(scroll.getHeight()) - _dp(self.context, 48)
            if bottom > visible_bottom:
                scroll.smoothScrollBy(0, bottom - visible_bottom)
            elif top < visible_top:
                scroll.smoothScrollBy(0, top - visible_top)
        except Exception as error:
            _log("curve reveal", error)

    def _build(self):
        from android.view import ViewGroup
        from android.widget import LinearLayout, ScrollView, TextView

        context = self.context
        root = LinearLayout(context)
        root.setOrientation(LinearLayout.VERTICAL)
        root.setBackgroundColor(_color(_PAGE_BG))
        root.setLayoutParams(ViewGroup.LayoutParams(-1, -1))
        self.root = root
        self._pad_for_ime(root)

        scroll = ScrollView(context)
        scroll.setLayoutParams(LinearLayout.LayoutParams(-1, -1))
        self.scroll = scroll
        body = LinearLayout(context)
        body.setOrientation(LinearLayout.VERTICAL)
        body.setPadding(_dp(context, 10), 0, _dp(context, 10), _dp(context, 12))
        body.setLayoutParams(LinearLayout.LayoutParams(-1, -2))
        try:
            body.setClipChildren(False)
            body.setClipToPadding(False)
        except Exception as error:
            _log("body clip", error)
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

        # 温度曲线卡片（多段温度定时，曲线图与数字框双向同步）
        metrics = context.getResources().getDisplayMetrics()
        screen_w = max(360, int(metrics.widthPixels))
        curve_card = self._card()
        # 曲线图和数字框左右顶格：抵消 body 的 10dp 内边距并按屏幕宽度撑满
        card_params = LinearLayout.LayoutParams(screen_w, -2)
        card_params.setMargins(-_dp(context, 10), _dp(context, 8), -_dp(context, 10), 0)
        curve_card.setLayoutParams(card_params)
        curve_card.setPadding(0, _dp(context, 9), 0, _dp(context, 9))
        self.curve_segments = [list(item) for item in _DEFAULT_CURVE]
        self._curve_syncing = False
        self._curve_load_store()

        title = self._text("温度曲线（多段定时）", 14, _INK, True)
        title.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        curve_card.addView(title)
        hint = self._text("拖动圆点调节，松手吸附0.5℃；长按圆点删除；88=关机 77=吹风", 11, _MUTED)
        hint.setPadding(_dp(context, 12), _dp(context, 4), _dp(context, 12), 0)
        curve_card.addView(hint)

        from android.widget import EditText, HorizontalScrollView, ImageView
        self.curve_viewport_w = screen_w
        self.curve_h = _dp(context, 360)
        self.curve_scroll = HorizontalScrollView(context)
        self.curve_scroll.setLayoutParams(LinearLayout.LayoutParams(-1, self.curve_h + _dp(context, 12)))
        self.curve_scroll.setHorizontalScrollBarEnabled(True)
        self.curve_scroll.setScrollbarFadingEnabled(False)
        self.curve_scroll.setOnTouchListener(_touch_class()(self._curve_scroll_touch))
        try:
            self.curve_scroll.setBackgroundColor(_color(_SOFT))
        except Exception as error:
            _log("curve scroll bg", error)
        self.curve_view = ImageView(context)
        self.curve_view.setScaleType(ImageView.ScaleType.FIT_XY)
        self.curve_view.setOnTouchListener(_touch_class()(self._curve_touch))
        self.curve_scroll.addView(self.curve_view)
        curve_card.addView(self.curve_scroll)
        self._curve_rebuild_canvas()

        row = self._row(6)
        row.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        row.addView(self._button("＋ 加一段", self.on_curve_add, _SOFT, _INK, 12, 34))
        row.addView(self._button("删除末段", self.on_curve_del, _SOFT, _INK, 12, 34))
        row.addView(self._button("撤销", self.on_curve_undo, _SOFT, _INK, 12, 34))
        curve_card.addView(row)

        self.curve_input = EditText(context)
        self.curve_input.setHint("如 2810 28.5_99（整数4位；小数用 温度_分钟）")
        self.curve_input.setTextSize(15.0)
        self.curve_input.setTextColor(_color(_INK))
        self.curve_input.setHintTextColor(_color(_MUTED))
        self.curve_input.setSingleLine(True)
        self.curve_input.setGravity(17)
        self.curve_input.setPadding(_dp(context, 10), _dp(context, 4),
                                    _dp(context, 10), _dp(context, 4))
        self.curve_input.setBackground(_rounded(context, _SOFT, 0))
        self.curve_input.setLayoutParams(LinearLayout.LayoutParams(-1, _dp(context, 44)))
        try:
            from android.text import InputType
            from android.text.method import DigitsKeyListener
            self.curve_input.setInputType(InputType.TYPE_CLASS_NUMBER)
            self.curve_input.setKeyListener(DigitsKeyListener.getInstance("0123456789 ._"))
        except Exception as error:
            _log("curve input", error)
        self._curve_set_text(format_curve_text(self.curve_segments))
        self.curve_input.addTextChangedListener(_text_watch_class()(self._on_curve_text))
        try:
            self.curve_input.setOnFocusChangeListener(_focus_class()(self._on_curve_input_focus))
        except Exception as error:
            _log("curve input focus", error)
        curve_card.addView(self.curve_input)

        row = self._row(8)
        row.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        row.addView(self._button("启动曲线", self.on_curve_start, _ACCENT, "#FFFFFF", 13, 36))
        row.addView(self._button("停止曲线", self.on_curve_stop, _SOFT, _INK, 13, 36))
        curve_card.addView(row)

        row = self._row(8)
        row.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        row.addView(self._button("新增曲线", self.on_curve_new, _SOFT, _INK, 12, 34))
        row.addView(self._button("保存曲线", self.on_curve_save, _SOFT, _INK, 12, 34))
        row.addView(self._button("曲线列表", self.on_curve_list, _SOFT, _INK, 12, 34))
        row.addView(self._button("重命名", self.on_curve_rename, _SOFT, _INK, 12, 34))
        curve_card.addView(row)

        self.curve_status = self._text("", 11, _MUTED)
        self.curve_status.setPadding(_dp(context, 12), _dp(context, 4), _dp(context, 12), 0)
        curve_card.addView(self.curve_status)
        body.addView(curve_card)
        self._curve_tick_proxy = _runnable_class()(self._curve_tick)
        self._draw_curve()
        self._update_curve_status()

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
            self._update_curve_status()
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
        if not target:
            # 主动关机：正在跑的曲线必须一起取消，否则下一段又会把空调开回来
            try:
                if (_ENGINE.snapshot().get("curve") or {}).get("running"):
                    _ENGINE.stop_curve("已关机，温度曲线已取消")
                    self._update_curve_status()
                    self._draw_curve()
                    _toast(self.context, "已关机，曲线已取消")
            except Exception as error:
                _log("power stop curve", error)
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
        self._curve_cancel_long()
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._curve_disallow(False)
        try:
            self._curve_autosave_now()
        except Exception as error:
            _log("curve flush on dispose", error)
        for attr in ("_curve_tick_proxy", "_curve_scroll_end_proxy", "_curve_autosave_proxy", "_curve_reveal_proxy", "_curve_zoom_scroll_proxy"):
            proxy = getattr(self, attr, None)
            if proxy is not None:
                try:
                    _handler().removeCallbacks(proxy)
                except Exception as error:
                    _log("curve cancel proxy", error)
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


