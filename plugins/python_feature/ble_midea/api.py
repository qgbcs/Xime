# @pkg 模块：对外入口：build_view / RPC 接口
from .ac import FEATURE_LABELS, FRAME_FEATURES, MODE_BY_NAME, PROP_FEATURES, WIND_BY_NAME, build_angle_payload, build_prop_payload, build_screen_toggle, snap_angle  # @pkg
from .auto import _auto_connect, _config_path, _load_auto, _refresh_page, _save_auto, _start_scan  # @pkg
from .base import _ACTIVE, _log, _post, json, threading, time  # @pkg
from .page import _Page, _install_back_handler  # @pkg
from .ui import _ENGINE, _apply_timing  # @pkg
# @pkg 分隔线（组装时整行剔除）


# ============================================================ 对外入口

def build_view(context):
    """FeedbackActivity.onCreate 主线程调用：只建 View，扫描/握手全在后台。"""
    page = _Page(context)
    _ACTIVE.clear()
    _ACTIVE["page"] = page
    _install_back_handler(context, page)
    _ENGINE.start()
    _ENGINE.attach(context, _refresh_page)
    page.render()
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


def wind_angle(kind="ud", value=None, wait=15.0):
    """RPC：下发固定风向角度。kind=ud/lr，value 吸附到 1/25/50/75/100 五档。

    0xB0 属性帧设备不回包（只蜂鸣），所以发一帧不重传，再用 0xB1 查回读值确认。
    """
    kind = str(kind or "ud").lower()
    if kind not in ("ud", "lr"):
        return _rpc({"ok": False, "error": "未知方向: %s" % kind})
    if value is None:
        return _rpc({"ok": False, "error": "必须给角度值 value"})
    value = snap_angle(value)
    prop = (0x09, 0x00) if kind == "ud" else (0x0A, 0x00)
    _ENGINE.request(None, "固定风向 %s %d" % (kind.upper(), value),
                    lambda order: build_angle_payload(kind, value, order),
                    fire_and_forget=True, query_props=[prop])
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
