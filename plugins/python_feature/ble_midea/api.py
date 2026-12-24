# @pkg 模块：对外入口：build_view / RPC 接口
from .ac import FEATURE_LABELS, FRAME_FEATURES, MODE_BY_NAME, MODE_COOL, MODE_HEAT, PROP_FEATURES, WIND_BY_NAME, build_angle_payload, build_prop_payload, build_screen_toggle, parse_curve_text, snap_angle  # @pkg
from .auto import _auto_connect, _config_path, _find_device, _load_auto, _refresh_page, _save_auto, _start_scan  # @pkg
from .base import _ACTIVE, _log, _post, _toast, json, threading, time  # @pkg
from .page import _Page, _install_back_handler  # @pkg
from .ui import _ENGINE, _apply_timing  # @pkg
# @pkg 分隔线（组装时整行剔除）


# ============================================================ 对外入口

def _apply_task_label(context, label="空调"):
    """把最近任务卡片标题固定成页面名（默认“空调”）。

    FeedbackActivity.onCreate 先按已固定的桌面图标反查标签，而旧的“制热27℃/制冷26℃”
    动作图标目标仍是 FeedbackActivity + python_module=feature_midea，也在匹配范围里，
    任务卡就被挂成动作名。这里建完页面直接覆盖标题，不必重编 APK。
    """
    try:
        from android.app import ActivityManager
        context.setTaskDescription(ActivityManager.TaskDescription(str(label)))
    except Exception as error:
        _log("task label", error)


def _apply_orientation(context):
    """把空调页锁定为竖屏（系统开了自动旋转也不跟随）。

    纯 Python 侧调 Activity.setRequestedOrientation，不需要改 Manifest、不重编 APK；
    只作用于本模块自己的 FeedbackActivity 实例，不影响设置页/输入法；失败只记日志。
    """
    try:
        from android.content.pm import ActivityInfo
        context.setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_PORTRAIT)
    except Exception as error:
        _log("orientation", error)


def build_view(context):
    """FeedbackActivity.onCreate 主线程调用：只建 View，扫描/握手全在后台。"""
    page = _Page(context)
    _ACTIVE.clear()
    _ACTIVE["page"] = page
    _install_back_handler(context, page)
    _ENGINE.start()
    _ENGINE.attach(context, _refresh_page)
    page.render()
    _apply_task_label(context)   # 旧桌面动作图标会把最近任务标题顶成“制热27℃”，这里改回页面名
    _apply_orientation(context)  # 空调页固定竖屏，不跟随系统自动旋转
    _auto_connect(context)   # 打开即按已配置设备自动扫描并连接（未配置则只提示）
    return page.root


def release_page(context=None):
    """FeedbackActivity.onDestroy 回调：只释放自己那个页面。

    热更新后旧 Activity 的 onDestroy 会晚于新页面 build_view 到达，
    无条件 pop 会把新页面的注册项删掉（RPC 侧误判“页面未打开”），
    所以先比对 context，不是自己的页面就不动。
    """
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


def close_page():
    page = _ACTIVE.get("page")
    if page is None:
        return json.dumps({"ok": False})
    page.dispose()
    _post(page.context.finish)
    return json.dumps({"ok": True})


def init(files_dir=None):
    return True


def on_activity_result(context, request_code, result_code, data):
    """权限回调：授权后自动重试扫描。"""
    try:
        if int(request_code) != 0x4D42:
            return None
        _ENGINE.attach(context, _refresh_page)
        if _ENGINE.ble is not None and not _ENGINE.ble.missing_permissions():
            if _ENGINE.ble.start_scan():
                _ENGINE.note("权限已授予，继续扫描")
    except Exception as error:
        _log("on_activity_result", error)
    return None


def _rpc(payload):
    return json.dumps(payload, ensure_ascii=False)


def state():
    return _rpc(_ENGINE.snapshot())


def get_auto():
    """RPC：读取“下次打开自动连接”的设备配置。"""
    try:
        return _rpc({"ok": True, "auto": _load_auto(force=True), "path": _config_path()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def set_auto(address, name=""):
    """RPC：设置自动连接设备（保存到设备 JSON）。"""
    try:
        return _rpc({"ok": True, "auto": _save_auto(address, name), "path": _config_path()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def clear_auto():
    """RPC：清除自动连接设备。"""
    try:
        return _rpc({"ok": True, "auto": _save_auto(None)})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def scan(timeout=6.0):
    """RPC：扫描指定秒数，返回设备列表。"""
    try:
        context = _ACTIVE["page"].context if "page" in _ACTIVE else None
        if context is None:
            return _rpc({"ok": False, "error": "页面未打开，先调用 open_midea"})
        _ENGINE.attach(context, _refresh_page)
        if not _start_scan(context):
            return _rpc({"ok": False, "error": _ENGINE.snapshot().get("error")})
        deadline = time.time() + float(timeout or 6.0)
        while time.time() < deadline:
            time.sleep(0.2)
        devices = _ENGINE.snapshot()["devices"]
        return _rpc({"ok": True, "devices": devices})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def connect(address, wait=20.0):
    """RPC：连接指定 MAC 并等握手完成，返回最终状态。"""
    try:
        _ENGINE.put(("connect", address))
        deadline = time.time() + float(wait or 20.0)
        while time.time() < deadline:
            time.sleep(0.3)
            snapshot = _ENGINE.snapshot()
            if snapshot["connection"] == "connected":
                time.sleep(1.5)
                snapshot = _ENGINE.snapshot()
                return _rpc({"ok": True, "state": snapshot})
            if snapshot["connection"] == "idle" and snapshot["error"]:
                return _rpc({"ok": False, "error": snapshot["error"]})
        return _rpc({"ok": False, "error": "超时未连接", "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def disconnect():
    _ENGINE.put(("disconnect", None))
    return _rpc({"ok": True})


def refresh(wait=10.0):
    """RPC：主动查询一次，等设备回包后返回状态。"""
    _ENGINE.request(None, "查询")
    deadline = time.time() + float(wait or 10.0)
    while time.time() < deadline:
        time.sleep(0.3)
        snapshot = _ENGINE.snapshot()
        logs = snapshot.get("logs") or []
        if logs and ("操作完成" in logs[-1] or "错误" in logs[-1]):
            return _rpc({"ok": "操作完成" in logs[-1], "state": snapshot})
    return _rpc({"ok": False, "error": "等待超时", "state": _ENGINE.snapshot()})


def power(on=True, wait=15.0):
    target = 1 if on else 0
    _ENGINE.request(lambda ac: setattr(ac, "run_status", target), "开机" if target else "关机")
    return _wait_state(wait)


def mode(name, wait=15.0):
    code = MODE_BY_NAME.get(str(name))
    if code is None:
        return _rpc({"ok": False, "error": "未知模式: %s" % name})
    _ENGINE.request(lambda ac: setattr(ac, "mode", code), "模式 %s" % name)
    return _wait_state(wait)


def temperature(value, wait=15.0):
    target = max(16.0, min(30.0, float(value)))

    def mutate(ac):
        ac.temp_set = target
        ac.temp_set2 = target

    _ENGINE.request(mutate, "温度 %.1f" % target)
    return _wait_state(wait)


def fan(name, wait=15.0):
    code = WIND_BY_NAME.get(str(name))
    if code is None:
        return _rpc({"ok": False, "error": "未知风速: %s" % name})
    _ENGINE.request(lambda ac: setattr(ac, "wind_speed", code), "风速 %s" % name)
    return _wait_state(wait)


def swing(up_down=None, left_right=None, wait=15.0):
    snapshot = _ENGINE.snapshot()
    ud = 1 if (snapshot["up_down"] if up_down is None else bool(up_down)) else 0
    lr = 1 if (snapshot["left_right"] if left_right is None else bool(left_right)) else 0

    def mutate(ac):
        ac.left_up_down = ud
        ac.right_up_down = ud
        ac.left_left_right = lr
        ac.right_left_right = lr

    _ENGINE.request(mutate, "摆风 ud=%d lr=%d" % (ud, lr))
    return _wait_state(wait)


def _fixed_angle(kind, value):
    """下发固定角度（UI 滑动条与 RPC wind_angle 共用）。返回 (ok, error)。

    该方向正在摆风时，先发 0x40 控制帧关摆风，并把摆风状态本地乐观关掉（按钮立刻
    取消选中），等 op 清空（0x40 回包）后再发 0xB0 角度帧，避免设备把刚写的角度归零。
    0xB0 属性帧设备不回包（只蜂鸣），所以角度帧只写一帧不重传，再用 0xB1 刷回读。
    """
    kind = str(kind or "").lower()
    if kind not in ("ud", "lr"):
        return False, "未知方向: %s" % kind
    snapshot = _ENGINE.snapshot()
    if (snapshot.get("connection") or "idle") != "connected":
        return False, "未连接设备"
    value = snap_angle(value)
    prop = (0x09, 0x00) if kind == "ud" else (0x0A, 0x00)

    def send():
        _ENGINE.request(None, "固定风向 %s %d" % (kind.upper(), value),
                        lambda order: build_angle_payload(kind, value, order),
                        fire_and_forget=True, query_props=[prop])

    swinging = bool(snapshot.get("up_down") if kind == "ud" else snapshot.get("left_right"))
    if not swinging:
        send()
        return True, ""

    def stop_swing(ac):
        if kind == "ud":
            ac.left_up_down = 0
            ac.right_up_down = 0
        else:
            ac.left_left_right = 0
            ac.right_left_right = 0

    _ENGINE.request(stop_swing, "固定角度：关闭 %s 摆风" % kind.upper())
    try:
        _ENGINE.set_local("up_down" if kind == "ud" else "left_right", False)
    except Exception as error:
        _log("swing local", error)

    def later():
        """等关摆风的 0x40 回包（op 清空）后再写角度，最多等 8 秒。"""
        deadline = time.time() + 8.0
        while time.time() < deadline:
            try:
                with _ENGINE.lock:
                    if _ENGINE.op is None:
                        break
            except Exception:
                break
            time.sleep(0.15)
        send()

    threading.Thread(target=later, name="midea-angle", daemon=True).start()
    return True, ""


def wind_angle(kind="ud", value=None, wait=15.0):
    """RPC：下发固定风向角度。kind=ud/lr，value 吸附到 1/25/50/75/100 五档。

    该方向正摆风时先关摆风再写角度（与 UI 滑动条同一入口 _fixed_angle），
    0xB0 属性帧设备不回包（只蜂鸣），所以发一帧不重传，再用 0xB1 查回读值确认。
    """
    kind = str(kind or "ud").lower()
    if value is None:
        return _rpc({"ok": False, "error": "必须给角度值 value"})
    ok, error = _fixed_angle(kind, value)
    if not ok:
        return _rpc({"ok": False, "error": error})
    value = snap_angle(value)
    deadline = time.time() + float(wait or 15.0)
    while time.time() < deadline:
        time.sleep(0.3)
        angle = _ENGINE.snapshot().get("angle_" + kind) or {}
        if angle.get("cur") is not None and int(angle["cur"]) == value:
            return _rpc({"ok": True, "angle": value, "state": _ENGINE.snapshot()})
    return _rpc({"ok": False, "error": "下发后没读到角度回包", "angle": value,
                 "state": _ENGINE.snapshot()})

def query_angle(wait=8.0):
    """RPC：主动查询固定风向角度（逐个属性发 0xB1：0x79/0x7A/0x09/0x0A）。"""
    snapshot = _ENGINE.snapshot()
    if snapshot.get("connection") != "connected":
        return _rpc({"ok": False, "error": "未连接设备", "state": snapshot})
    _ENGINE.queue_angle_query()
    page = _ACTIVE.get("page")
    if page is not None:
        page._angle_sync = time.monotonic() + 5.0
    deadline = time.time() + float(wait or 6.0)
    while time.time() < deadline:
        time.sleep(0.3)
        snapshot = _ENGINE.snapshot()
        for key in ("ud", "lr"):
            angle = snapshot.get("angle_" + key) or {}
            if angle.get("up") is not None or angle.get("cur") is not None:
                return _rpc({"ok": True, "state": snapshot})
    return _rpc({"ok": False, "error": "等待角度回包超时", "state": _ENGINE.snapshot()})


def screen_led(wait=12.0):
    """RPC：切换空调屏显（LED）开关。

    协议只提供“切换”指令（0x41 C1 …，见 ac.build_screen_toggle），没有绝对值写入，
    所以发一帧后立刻查询一次 0xC0，用回读的 screen 值（0x07 = 熄屏，其余 = 亮屏）判断结果。
    """
    snapshot = _ENGINE.snapshot()
    if snapshot.get("connection") != "connected":
        return _rpc({"ok": False, "error": "未连接设备", "state": snapshot})
    before = snapshot.get("screen")
    try:
        payload = build_screen_toggle(_ENGINE._next_order(), bool(snapshot.get("buzzer", True)))
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})
    if not _ENGINE.send_raw(payload):
        return _rpc({"ok": False, "error": "写入失败（链路不可用）", "state": _ENGINE.snapshot()})
    time.sleep(0.5)
    _ENGINE.request(None, "查询屏显")
    deadline = time.time() + float(wait or 12.0)
    while time.time() < deadline:
        time.sleep(0.3)
        snap = _ENGINE.snapshot()
        logs = snap.get("logs") or []
        if logs and ("操作完成" in logs[-1] or "错误" in logs[-1]):
            value = snap.get("screen")
            return _rpc({"ok": value is not None, "before": before, "screen": value,
                         "screen_on": None if value is None else int(value) != 7, "state": snap})
    return _rpc({"ok": False, "error": "等待回包超时",
                 "screen": _ENGINE.snapshot().get("screen"), "state": _ENGINE.snapshot()})



def _send_feature(name, on=None):
    """下发一个美居功能开关；返回 (ok, 标签)。

    - 属性类（防直吹 0x42、无风感 0x18、自清洁 0x39、自动防直吹 0x26/02、
      防过冷 0x49）走 0xB0 单属性帧；
    - 其余走 0x40 控制帧（舒睡/强劲/省电/节能/电辅热/自然风/蜂鸣）。
    on 为 None 时按当前状态取反。
    """
    name = str(name or "")
    label = FEATURE_LABELS.get(name, name)
    if name in PROP_FEATURES:
        ident, sub = PROP_FEATURES[name]
        key = "%02X/%02X" % (ident, sub)
        current = (_ENGINE.snapshot().get("props") or {}).get(key)
        if name == "against_cool":
            # 实测 0x42 只接受 1/2（写 0、3 设备直接忽略）；1 和 2 对应哪一档还没定论，
            # 所以 on 传 1/2 就原样下发，不传则在两档之间切换，界面显示回读值。
            value = (2 if int(current or 0) == 1 else 1) if on is None else int(on)
            if value not in (1, 2):
                return False, "防直吹只支持 1/2 两档"
            label = "防直吹=%d" % value
        else:
            value = (0 if int(current or 0) else 1) if on is None else (1 if on else 0)
            label = "%s %s" % (label, "开" if value else "关")
        _ENGINE.request(None, label,
                        lambda order, i=ident, s=sub, v=value: build_prop_payload(i, s, v, order),
                        fire_and_forget=True, query_props=[(ident, sub)])
        # 属性帧不回包，先本地乐观翻转，按钮立刻跟手；0xB1 回读到了再以设备值为准。
        try:
            props = dict(_ENGINE.snapshot().get("props") or {})
            props[key] = int(value)
            _ENGINE.set_local("props", props)
        except Exception as error:
            _log("feature local", error)
        return True, label
    field = FRAME_FEATURES.get(name)
    if field is None:
        return False, "未知功能: %s" % name
    with _ENGINE.lock:
        current = int(getattr(_ENGINE.ac, field) or 0)
    if on is None:
        target = 0 if current else 1
    else:
        target = 1 if on else 0

    def mutate(ac):
        setattr(ac, field, target)

    _ENGINE.request(mutate, "%s %s" % (label, "开" if target else "关"))
    try:
        _ENGINE.set_local(name, bool(target))
    except Exception as error:
        _log("feature local", error)
    return True, label


def feature(name, on=None, wait=0.0):
    """RPC：美居功能开关。name 见 FEATURE_LABELS，on 省略则取反。

    wait>0 时等设备回包再返回；默认 0 直接返回（属性帧设备不一定回包）。
    """
    try:
        ok, label = _send_feature(name, on)
        if not ok:
            return _rpc({"ok": False, "error": label})
        if float(wait or 0) > 0:
            return _wait_state(wait)
        return _rpc({"ok": True, "action": label, "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def timing(kind, minutes=0, wait=15.0):
    """RPC：设备端定时。kind=off/on/clear，minutes 为“N 分钟后”。"""
    kind = str(kind or "").lower()
    minutes = int(minutes or 0)
    if kind not in ("off", "on", "clear"):
        return _rpc({"ok": False, "error": "未知定时类型: %s" % kind})
    if kind != "clear" and minutes <= 0:
        return _rpc({"ok": False, "error": "分钟数必须大于 0"})

    def mutate(ac):
        _apply_timing(ac, kind, minutes)

    label = {"off": "%d 分钟后关机" % minutes,
             "on": "%d 分钟后开机" % minutes}.get(kind, "取消定时")
    _ENGINE.request(mutate, label)
    return _wait_state(wait)


def curve_start(t="", wait=0.0):
    """RPC：启动温度曲线。t 形如 '2701 2501 2608'（每 4 位：2 位温度/88/77 + 2 位分钟）。"""
    try:
        if isinstance(t, (list, tuple)):
            segments = [[int(item[0]), int(item[1])] for item in t]
            error = ""
        else:
            segments, error = parse_curve_text(t)
        if not segments:
            return _rpc({"ok": False, "error": error or "曲线为空"})
        if not _ENGINE.start_curve(segments):
            snapshot = _ENGINE.snapshot()
            return _rpc({"ok": False, "error": snapshot.get("error") or "启动失败",
                         "state": snapshot})
        if float(wait or 0) > 0:
            time.sleep(float(wait))
        return _rpc({"ok": True, "segments": segments, "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def curve_stop():
    """RPC：停止温度曲线。"""
    try:
        active = _ENGINE.stop_curve("已停止温度曲线")
        return _rpc({"ok": True, "stopped": bool(active), "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def curve_watchdog():
    """task_manager 每 10 分钟调用：同步运行中曲线；进程重启/断线时自动恢复。

    未开启曲线时由自身清理任务，不产生常驻负担；所有异常只降级。
    """
    try:
        state = _ENGINE.load_curve_run()
        if not state:
            _ENGINE.sync_curve_task(False)
            return "idle"
        started_at = float(state.get("started_at") or 0.0)
        total_seconds = sum(int(item[1]) for item in (state.get("segments") or [])) * 60.0
        if time.time() - started_at >= total_seconds:
            _ENGINE.clear_curve_run()
            _ENGINE.stop_curve("曲线已结束")
            return "finished"
        snapshot = _ENGINE.snapshot()
        if (snapshot.get("curve") or {}).get("running"):
            _ENGINE.save_curve_run()
            return "synced"
        context = None
        page = _ACTIVE.get("page")
        if page is not None:
            context = page.context
        if context is None:
            try:
                from android.app import ActivityThread
                context = ActivityThread.currentApplication()
            except Exception as error:
                _log("watchdog context", error)
        if context is None:
            return "no_context"
        _ENGINE.start()
        _ENGINE.attach(context, _refresh_page)
        error = _shortcut_connect(context)
        if error:
            _ENGINE.note("曲线同步：连接失败 %s" % error)
            return "connect_failed: %s" % error
        snapshot = _ENGINE.snapshot()
        if (snapshot.get("curve") or {}).get("running"):
            _ENGINE.save_curve_run()
            return "synced"
        if time.time() - started_at >= total_seconds:
            _ENGINE.clear_curve_run()
            _ENGINE.stop_curve("曲线已结束")
            return "finished"
        if _ENGINE.resume_curve(state):
            _ENGINE.note("曲线 watchdog 已恢复运行")
            return "resumed"
        return "resume_failed"
    except Exception as error:
        _log("curve watchdog", error)
        return "error: %s" % error


def _wait_state(wait):
    """等到引擎记录“操作完成/错误”，最多 wait 秒。"""
    deadline = time.time() + float(wait or 15.0)
    while time.time() < deadline:
        time.sleep(0.3)
        snapshot = _ENGINE.snapshot()
        if snapshot["connection"] != "connected":
            return _rpc({"ok": False, "state": snapshot})
        logs = snapshot.get("logs") or []
        if logs and "操作完成" in logs[-1]:
            return _rpc({"ok": True, "state": snapshot})
        if logs and "错误" in logs[-1]:
            return _rpc({"ok": False, "error": logs[-1], "state": snapshot})
    return _rpc({"ok": False, "error": "等待超时", "state": _ENGINE.snapshot()})


# ============================================================ 桌面动作快捷方式

_SHORTCUT_MODES = {"heat": ("制热", MODE_HEAT), "cool": ("制冷", MODE_COOL)}


def shortcut_templates():
    """桌面图标模板（约定式依赖注入）：图标管理新建页读取并自动填写配置。

    空调业务参数集中在这里维护，shortcut_ui 不硬编码空调动作；新增常用温度/模式只需加一项。
    """
    return [
        {"key": "midea_off", "label": "空调关机", "icon_text": "关",
         "bg": "#6B7280", "fg": "#FFFFFF",
         "module": "feature_midea", "func": "run_shortcut_action",
         "args": {"action": "off"}},
        {"key": "midea_cool_26", "label": "制冷26℃", "icon_text": "26",
         "bg": "#1A73E8", "fg": "#FFFFFF",
         "module": "feature_midea", "func": "run_shortcut_action",
         "args": {"action": "cool", "temp": 26}},
        {"key": "midea_heat_27", "label": "制热27℃", "icon_text": "27",
         "bg": "#DC2626", "fg": "#FFFFFF",
         "module": "feature_midea", "func": "run_shortcut_action",
         "args": {"action": "heat", "temp": 27}},
        {"key": "midea_cool_24", "label": "制冷24℃", "icon_text": "24",
         "bg": "#1A73E8", "fg": "#FFFFFF",
         "module": "feature_midea", "func": "run_shortcut_action",
         "args": {"action": "cool", "temp": 24}},
        {"key": "midea_heat_20", "label": "制热20℃", "icon_text": "20",
         "bg": "#DC2626", "fg": "#FFFFFF",
         "module": "feature_midea", "func": "run_shortcut_action",
         "args": {"action": "heat", "temp": 20}},
    ]


def _shortcut_target(args):
    """把快捷方式参数翻译成一次控制帧的 mutate；未知动作返回 (None, "")。"""
    action = str(args.get("action") or "").lower()
    if action == "off":
        return (lambda ac: setattr(ac, "run_status", 0)), "关机"
    if action not in _SHORTCUT_MODES:
        return None, ""
    label, mode = _SHORTCUT_MODES[action]
    temp = max(16.0, min(30.0, float(args.get("temp") or 26.0)))
    elec = 1 if args.get("elec_heat") else 0

    def mutate(ac):
        ac.run_status = 1
        ac.mode = mode
        ac.temp_set = temp
        ac.temp_set2 = temp
        ac.elec_heat = elec

    detail = "%s %.1f%s" % (label, temp, " + 电辅热" if elec else "")
    return mutate, detail


def _shortcut_connect(context, wait_scan=20.0, wait_connect=25.0):
    """无页面时的连接流程：已连接直接复用，否则扫描→连接→等握手。返回错误文本。"""
    if _ENGINE.snapshot().get("connection") == "connected":
        return ""
    auto = _load_auto() or {}
    address = str(auto.get("address") or "").strip().upper()
    if not address:
        return "未配置自动连接空调（先打开空调页并点设备右侧 ☆）"
    _ENGINE.attach(context, _refresh_page)
    if _ENGINE.ble is None:
        return "蓝牙不可用"
    try:
        _ENGINE.ble.start_scan()
    except Exception as error:
        return "扫描启动失败: %s: %s" % (type(error).__name__, error)
    found = False
    deadline = time.time() + float(wait_scan)
    while time.time() < deadline:
        time.sleep(0.4)
        snapshot = _ENGINE.snapshot()
        if snapshot.get("connection") != "idle":
            break
        if _find_device(snapshot.get("devices") or [], address):
            found = True
            break
    snapshot = _ENGINE.snapshot()
    if snapshot.get("connection") == "idle":
        if not found:
            try:
                _ENGINE.ble.stop_scan()
            except Exception:
                pass
            return "扫描 %.0f 秒未发现 %s" % (float(wait_scan), address)
        _ENGINE.put(("connect", address))
    if _ENGINE.snapshot().get("connection") != "connected":
        deadline = time.time() + float(wait_connect)
        while time.time() < deadline:
            time.sleep(0.3)
            snapshot = _ENGINE.snapshot()
            if snapshot.get("connection") == "connected":
                break
            if snapshot.get("connection") == "idle" and snapshot.get("error"):
                return str(snapshot.get("error"))
    if _ENGINE.snapshot().get("connection") != "connected":
        return "连接空调超时"
    time.sleep(1.0)
    return ""


def run_shortcut_action(context, args_json="{}"):
    """桌面动作图标入口：ShortcutActionActivity 调用，签名 func(appContext, argsJson)。

    动作：heat=制热（可选电辅热）、cool=制冷、off=关机，均按一次控制帧下发。
    Toast 文案由 Python 自己弹：成功明确到“制热27度”，失败把错误原文一起显示。
    返回值以 "error" 开头时 Kotlin 侧会再记一条“执行失败：<原文>”，保证异常可见。
    边缘功能：任何异常都只返回错误文本，不影响 MQTT/HTTP 主流程。
    """
    message = "快捷动作"
    done = threading.Event()

    def announce(text):
        """动作收尾：先放行慢提示线程，再弹唯一的一条结果 Toast。"""
        done.set()
        _toast(context, text)

    try:
        args = json.loads(args_json or "{}")
        if not isinstance(args, dict):
            args = {}
        action = str(args.get("action") or "").lower()
        message = _shortcut_message(action, args)
        mutate, detail = _shortcut_target(args)
        if mutate is None:
            announce("未知动作: %s" % action)
            return "error\n未知动作: %s" % action
        # 后台应用的 Toast 有系统限流（一个时间窗只放行一条），所以正常只弹最终结果；
        # 连接/回包超过 8 秒才补一条“连接中”，避免吃掉结果吐司的名额。
        threading.Thread(target=_slow_toast, args=(context, done, "%s 连接中…" % message),
                         name="midea-slow-toast", daemon=True).start()
        _ENGINE.start()
        _ENGINE.attach(context, _refresh_page)
        error = _shortcut_connect(context)
        if error:
            _ENGINE.note("快捷动作失败: %s" % error)
            announce("%s 失败：%s" % (message, error))
            return "error\n%s 失败：%s" % (message, error)
        _ENGINE.request(mutate, "快捷: %s" % detail)
        payload = json.loads(_wait_state(15.0))
        if payload.get("ok"):
            announce(message)
            return "ok %s" % message
        reason = payload.get("error") or "等待回包超时"
        announce("%s 失败：%s" % (message, reason))
        return "error\n%s 失败：%s" % (message, reason)
    except Exception as error:
        announce("%s 失败：%s: %s" % (message, type(error).__name__, error))
        return "error\n%s 失败：%s: %s" % (message, type(error).__name__, error)


def _slow_toast(context, done, text, delay=8.0):
    """动作完成前超时才提示一次，正常路径不占用 Toast 限流名额。"""
    try:
        if not done.wait(float(delay)):
            _toast(context, text)
    except Exception as error:
        _log("slow toast", error)


def shortcut_open(application_context, args="{}"):
    """桌面图标目标：拉起 FeedbackActivity 的空调页面（通用 UI 宿主）。"""
    try:
        label = "空调"
        try:
            payload = json.loads(args) if isinstance(args, str) else (args or {})
            if isinstance(payload, dict) and str(payload.get("label") or "").strip():
                label = str(payload.get("label")).strip()
        except Exception:
            pass
        from android.content import Intent
        from android.net import Uri
        from java import jclass

        host = jclass("com.kingzcheung.xime.ui.feedback.FeedbackActivity")
        intent = Intent(application_context, host)
        intent.setData(Uri.parse("xime://feature/feature_midea"))
        intent.addFlags(int(Intent.FLAG_ACTIVITY_NEW_TASK)
                        | int(Intent.FLAG_ACTIVITY_MULTIPLE_TASK))
        intent.putExtra("python_module", "feature_midea")
        intent.putExtra("python_module_label", label)
        application_context.startActivity(intent)
        return "opened"
    except BaseException as exc:
        return "error: %s: %s" % (type(exc).__name__, exc)


def _shortcut_message(action, args):
    """Toast 用的动作描述：制热27度 / 制冷26度 / 空调已关闭。"""
    if action == "off":
        return "空调已关闭"
    temp = int(round(float(args.get("temp") or 26)))
    if action == "heat":
        return "制热%d度" % temp
    return "制冷%d度" % temp


def open_midea(wait=8.0):
    """RPC：打开空调页面；页面未开时自动启动宿主 Activity。"""
    page = _ACTIVE.get("page")
    if page is not None:
        return _rpc({"ok": True, "launched": False})
    if not _launch_host("feature_midea"):
        return _rpc({"ok": False, "error": "launch_failed"})

    def waiter():
        deadline = time.time() + float(wait or 8.0)
        while time.time() < deadline:
            time.sleep(0.2)
            if _ACTIVE.get("page") is not None:
                return

    threading.Thread(target=waiter, daemon=True).start()
    return _rpc({"ok": True, "launched": True})


def _launch_host(module="feature_midea"):
    """用 Application context 启动 Python 页面宿主，不依赖 Kotlin 侧新增 RPC。"""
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
        application.startActivity(intent)
        return True
    except Exception as error:
        _log("launch host", error)
        return False
