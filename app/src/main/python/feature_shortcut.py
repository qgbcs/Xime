"""关屏桌面图标：HTTP 调用 x230 的 1122 端口，自动 IP 复用现有 server_mqtt 连接。

约束：
- 不新建 client_mqtt 连接；回复监听挂在 MQTTServer.mqtt_net 上。
- 回复 topic 上的消息只做 RPC 匹配，绝不转给 server.handle_message，避免回包风暴。
- 所有异常只记日志/Toast，不影响主流程。
"""
import ast
import json
import os
import re
import threading
import time
import urllib.request

DEFAULT_TOPIC = "x230"
DEFAULT_PORT = 1122
CONFIG_NAME = "screen_off.json"
REPLY_TOPIC_FALLBACK = "sys/device/response"
SCREEN_OFF_PATH = "/r=Win.user32.SendMessageW(0xFFFF,0x0112,0xF170,2)"
TEST_PATH = "/r=1+1"

AUTO_IP_CODE = (
    "import socket\n"
    "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
    "try:\n"
    "    s.connect(('8.8.8.8', 80))\n"
    "    r = s.getsockname()[0]\n"
    "finally:\n"
    "    s.close()\n"
)

_SHARED_LOCK = threading.RLock()


def _log(where, error):
    detail = "%s failed: %s: %s" % (where, type(error).__name__, error)
    try:
        from android.util import Log
        Log.e("xime-screen-off", detail[:500])
    except Exception:
        print(detail[:500])


def _appctx():
    from com.chaquo.python import Python
    return Python.getPlatform().getApplication()


def _config_path(appctx=None):
    ctx = appctx or _appctx()
    return os.path.join(str(ctx.getFilesDir().getAbsolutePath()), CONFIG_NAME)


def _load_config(appctx=None):
    path = _config_path(appctx)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_config(appctx, data):
    path = _config_path(appctx)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _valid_ipv4(text):
    parts = str(text).split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part.isdigit() or not 0 <= int(part) <= 255:
            return False
    return True


def normalize_host(value):
    host = str(value or "").strip()
    # 中文输入法可能给出全角数字/点，统一转半角后再校验
    host = host.translate(str.maketrans("０１２３４５６７８９．", "0123456789.")).replace("\u3000", "").strip()
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.split("/", 1)[0].split(":", 1)[0].strip()
    if not host or any(ch in host for ch in " \t\r\n"):
        return ""
    if _valid_ipv4(host):
        return host
    if re.match(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$", host):
        return host
    return ""


def get_ip(appctx=None):
    return normalize_host(_load_config(appctx).get("ip"))


def set_ip(appctx, ip):
    host = normalize_host(ip)
    if not host:
        return ""
    data = _load_config(appctx)
    data["ip"] = host
    data["updated_at"] = int(time.time())
    _save_config(appctx, data)
    return host


def normalize_topic(value):
    topic = str(value or "").strip()
    if not topic or any(ch in topic for ch in " \t\r\n"):
        return ""
    return topic


def get_topic(appctx=None):
    return normalize_topic(_load_config(appctx).get("topic")) or DEFAULT_TOPIC


def set_topic(appctx, topic):
    value = normalize_topic(topic) or DEFAULT_TOPIC
    data = _load_config(appctx)
    data["topic"] = value
    data["updated_at"] = int(time.time())
    _save_config(appctx, data)
    return value


def _toast(appctx, text):
    """Toast 优先走 Kotlin 的 ToastQueue：系统对后台 Toast 有限流，队列里单实例串行显示。

    队列不可用（旧 APK）时才回退到 Handler + dynamic_proxy 的老路。
    """
    body = str(text)
    try:
        from java import jclass
        jclass("com.kingzcheung.xime.util.ToastQueue").show(appctx, body)
        return
    except Exception as error:
        _log("toast queue", error)
    try:
        from android.os import Handler, Looper
        from android.widget import Toast
        from java import dynamic_proxy
        from java.lang import Runnable

        class _ToastRunnable(dynamic_proxy(Runnable)):
            def __init__(self, ctx, message):
                super().__init__()
                self.ctx = ctx
                self.message = message

            def run(self):
                Toast.makeText(self.ctx, self.message, Toast.LENGTH_SHORT).show()

        Handler(Looper.getMainLooper()).post(_ToastRunnable(appctx, body))
    except Exception as error:
        _log("_toast", error)


def _record(result, detail=""):
    try:
        from java import jclass
        controller = jclass("com.kingzcheung.xime.util.RpcUiController")
        payload = json.dumps({"result": result, "detail": str(detail)[:500],
                              "ts": int(time.time())}, ensure_ascii=False)
        controller.setState("screen_off.last_result", payload)
    except Exception:
        pass


def _record_torch(result):
    try:
        from java import jclass
        controller = jclass("com.kingzcheung.xime.util.RpcUiController")
        controller.setState("screen_off.torch", json.dumps(result, ensure_ascii=False))
    except Exception:
        pass


def turn_off_torch(appctx):
    """关闭本机摄像头闪光灯（手电筒）。

    用 CameraManager.setTorchMode(id, False) 逐颗关闭：
    - 只处理 FLASH_INFO_AVAILABLE 的摄像头，其余跳过；
    - 单颗失败只记录，不影响其他摄像头；
    - 任何异常都降级返回，绝不阻塞关屏主流程。
    """
    result = {"ok": False, "cameras": {}}
    try:
        from android.content import Context
        from android.hardware.camera2 import CameraCharacteristics

        manager = appctx.getSystemService(Context.CAMERA_SERVICE)
        if manager is None:
            result["error"] = "camera_manager_unavailable"
            return result
        for cam_id in list(manager.getCameraIdList()):
            try:
                chars = manager.getCameraCharacteristics(cam_id)
                if not chars.get(CameraCharacteristics.FLASH_INFO_AVAILABLE):
                    continue
                manager.setTorchMode(cam_id, False)
                result["cameras"][str(cam_id)] = "off"
            except Exception as error:
                result["cameras"][str(cam_id)] = "%s: %s" % (type(error).__name__, error)
        result["ok"] = True
    except Exception as error:
        result["error"] = "%s: %s" % (type(error).__name__, error)
    return result


def _url(host, path):
    return "http://%s:%d%s" % (host, DEFAULT_PORT, path)


def _http_get(host, path, timeout=6):
    with urllib.request.urlopen(_url(host, path), timeout=timeout) as response:
        body = response.read(300).decode("utf-8", "replace")
        return int(response.status), body


def run_screen_off(appctx):
    """桌面图标点击入口：先无阻塞发关屏 HTTP（不关心结果），再熄灭本机闪光灯。"""
    host = get_ip(appctx)
    if not host:
        _toast(appctx, "请先长按“关屏”图标设置 IP")
        return "no_ip"
    threading.Thread(target=_screen_off_worker, args=(appctx, host),
                     daemon=True).start()
    torch = turn_off_torch(appctx)
    _record_torch(torch)
    return "started"


SCREEN_OFF_MANUAL_IP_ACTION = "com.qgb.xime.action.SCREEN_OFF_MANUAL_IP"


def run_screen_off_action(application_context, args="{}"):
    """ShortcutActionActivity 动作入口：执行关屏；无 IP 时打开关屏配置页。"""
    try:
        result = run_screen_off(application_context)
        if result == "no_ip":
            try:
                from android.content import Intent
                from java import jclass

                config_cls = jclass(
                    "com.kingzcheung.xime.ui.shortcut.ScreenOffConfigActivity")
                intent = Intent(application_context, config_cls)
                intent.setAction(SCREEN_OFF_MANUAL_IP_ACTION)
                intent.addFlags(0x10000000)
                application_context.startActivity(intent)
            except Exception as error:
                _log("screen_off_config", error)
        return "silent:" + str(result)
    except BaseException as exc:
        return "error: %s: %s" % (type(exc).__name__, exc)


def show_time_action(application_context, args="{}"):
    """ShortcutActionActivity 动作入口：Toast 当前时间并记录状态（替代旧报时 Activity）。"""
    try:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        _toast(application_context, "当前时间：%s" % now)
        try:
            from java import jclass
            controller = jclass("com.kingzcheung.xime.util.RpcUiController")
            controller.setState("shortcut.last_toast", now)
        except Exception as error:
            _log("time_state", error)
        return "silent:ok"
    except BaseException as exc:
        return "error: %s: %s" % (type(exc).__name__, exc)


ACCESSIBILITY_COMPONENT = (
    "com.qgb.xime/com.kingzcheung.xime.service.XimeAccessibilityService")


def enable_accessibility_action(application_context, args="{}"):
    """ShortcutActionActivity 动作入口：直接写 Secure 设置开启 xime 无障碍服务。

    需要 WRITE_SECURE_SETTINGS（manifest 已声明，带 development 标志，可 adb pm grant）；
    未授权时 putString 抛 SecurityException，返回 error 由宿主 Toast 出来。
    """
    try:
        from java import jclass
        secure = jclass("android.provider.Settings$Secure")
        resolver = application_context.getContentResolver()
        comp = ACCESSIBILITY_COMPONENT
        current = str(secure.getString(resolver, "enabled_accessibility_services") or "")
        parts = [p for p in current.split(":") if p and p != comp]
        parts.append(comp)
        ok_list = bool(secure.putString(
            resolver, "enabled_accessibility_services", ":".join(parts)))
        ok_enabled = bool(secure.putString(resolver, "accessibility_enabled", "1"))
        if not (ok_list and ok_enabled):
            return "error: putString failed list=%s enabled=%s" % (ok_list, ok_enabled)
        try:
            controller = jclass("com.kingzcheung.xime.util.RpcUiController")
            controller.setState("accessibility.last_enable", time.strftime("%Y-%m-%d %H:%M:%S"))
        except Exception as error:
            _log("accessibility_state", error)
        _toast(application_context, "已开启无障碍服务")
        return "silent:ok"
    except BaseException as exc:
        return "error: %s: %s" % (type(exc).__name__, exc)


def _screen_off_worker(appctx, host):
    """后台发一次关屏 HTTP：不等待、不关心成功，只留痕供排查。"""
    try:
        status, body = _http_get(host, SCREEN_OFF_PATH)
        _record("ok", "%s %s" % (status, body))
    except Exception as error:
        _record("error", error)


def _server():
    try:
        import app as app_module
        server = getattr(app_module, "gms", None)
        if server is not None:
            return server
    except Exception:
        pass
    try:
        import server_mqtt as server_module
        return getattr(server_module, "gms", None)
    except Exception:
        return None


def _client_private_key():
    try:
        import server_mqtt as server_module
        raw = server_module._read_rpc_config_document()
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        return None
    for key in ("client_private_key", "client_key", "private_key"):
        value = raw.get(key)
        if value:
            return value
    return None


def _shared_state(server):
    net = server.mqtt_net
    with _SHARED_LOCK:
        state = getattr(net, "_xime_shared_rpc", None)
        if state is not None:
            return state
        # chained=True：拦截层挂在命名 handler 链首（multi_mqtt 新接口），
        # 回包帧返回 True 终止传播，PTY/SOCKS5/UI 后装只增不减，不会像
        # "包裹 message_callback"那样把本拦截层挤出调用链；
        # chained=False：老版本 manager 没有命名链，退回包裹链尾的旧行为。
        state = {"original": None, "pending": {}, "reply_topics": set(),
                 "chained": False}

        def _dispatch(topic, data, rx_broker):
            # 回包 topic 上的帧只做 RPC 匹配，绝不转给 server.handle_message：
            # 否则无 code 帧会被当成请求再回一包到同一 topic，自己收回又再
            # 回包，形成 1:1 自激环，几分钟就把分发队列(10000)顶满。
            if topic in state["reply_topics"]:
                if isinstance(data, dict):
                    req_id = data.get("req_id")
                    base = (req_id.split("|", 1)[0]
                            if isinstance(req_id, str) else req_id)
                    with _SHARED_LOCK:
                        pending = state["pending"].get(base)
                    if pending is not None and "code" not in data:
                        pending["response"] = dict(data)
                        pending["event"].set()
                # 命名链里必须显式消费；老链尾返回 None 保持原语义。
                return True if state["chained"] else None
            original = state["original"]
            if original is not None:
                try:
                    original(topic, data, rx_broker)
                except Exception as error:
                    _log("handle_message", error)
            return None

        add_handler = getattr(net, "add_message_handler", None)
        if callable(add_handler):
            # 命名前插：同名重复注册=原位替换，幂等且不排挤任何先装者。
            add_handler("xime_shared_rpc", _dispatch, front=True)
            state["chained"] = True
        else:
            state["original"] = net.message_callback
            net.set_on_message(_dispatch)
        net._xime_shared_rpc = state
        return state


def _ensure_reply_subscribed(net, state, reply_topic):
    with _SHARED_LOCK:
        if reply_topic in state["reply_topics"]:
            return True
    try:
        net.subscribe(reply_topic)
    except Exception as error:
        _log("_ensure_reply_subscribed", error)
        return False
    with _SHARED_LOCK:
        state["reply_topics"].add(reply_topic)
    return True


def _shared_rpc(server, topic, code, timeout=8.0):
    """复用 server.mqtt_net 发一次 RPC，不创建第二套 MQTT 连接。"""
    from multi_mqtt import get_req_id
    try:
        from rpc_executor import utc_ms
    except Exception:
        utc_ms = lambda: int(time.time() * 1000)

    net = server.mqtt_net
    reply_topic = getattr(server, "reply_topic", REPLY_TOPIC_FALLBACK) or REPLY_TOPIC_FALLBACK
    if reply_topic == getattr(server, "request_topic", None):
        return {"ok": False, "error": "reply_topic 与 request_topic 相同，拒绝安装回复监听"}
    state = _shared_state(server)
    if not _ensure_reply_subscribed(net, state, reply_topic):
        return {"ok": False, "error": "订阅 reply_topic 失败"}

    ms = int(utc_ms())
    req_id = get_req_id(ms)
    base_req_id = req_id.split("|", 1)[0] if isinstance(req_id, str) else req_id
    event = threading.Event()
    pending = {"event": event, "response": None}
    with _SHARED_LOCK:
        state["pending"][base_req_id] = pending
    try:
        request = {"req_id": req_id, "reply_topic": reply_topic,
                   "code": code, "timestamp": ms}
        key = _client_private_key()
        published = net.publish_broadcast(topic, request, client_private_key_bytes=key)
        if not published:
            return {"ok": False, "error": "没有可用的 broker"}
        if not event.wait(timeout):
            return {"ok": False, "error": "RPC 超时"}
        return pending["response"] or {"ok": False, "error": "空回包"}
    finally:
        with _SHARED_LOCK:
            state["pending"].pop(base_req_id, None)


def _extract_ip(response):
    if not isinstance(response, dict):
        return None
    if response.get("ok") is False and response.get("error"):
        return None
    values = [response.get("r"), response.get("stdout")]
    for value in values:
        text = value
        if isinstance(text, str):
            try:
                text = ast.literal_eval(text)
            except Exception:
                pass
        if isinstance(text, str):
            for match in re.finditer(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text):
                ip = match.group(0)
                if ip not in ("0.0.0.0", "127.0.0.1", "8.8.8.8") and _valid_ipv4(ip):
                    return ip
    return None


def auto_detect_ip(appctx, topic=None, timeout=8.0):
    try:
        topic = normalize_topic(topic) or get_topic(appctx)
        server = _server()
        if server is None:
            return {"ok": False, "error": "MQTT 未启动"}
        response = _shared_rpc(server, topic, AUTO_IP_CODE, timeout=timeout)
        ip = _extract_ip(response)
        if not ip:
            return {"ok": False, "error": "未获取到 IP",
                    "server_error": response.get("error") if isinstance(response, dict) else None}
        set_ip(appctx, ip)
        return {"ok": True, "ip": ip, "topic": topic}
    except Exception as error:
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}


def auto_detect_ip_json(appctx, topic=None, timeout=8.0):
    return json.dumps(auto_detect_ip(appctx, topic, timeout), ensure_ascii=False)


def test_connection(appctx):
    host = get_ip(appctx)
    if not host:
        return {"ok": False, "error": "未设置 IP"}
    try:
        status, body = _http_get(host, TEST_PATH)
        return {"ok": status == 200, "status": status, "body": body}
    except Exception as error:
        return {"ok": False, "error": str(error)}


def test_connection_json(appctx):
    return json.dumps(test_connection(appctx), ensure_ascii=False)


def set_client_private_key(value):
    """把签名私钥写入手机 files/rpc.json（只保留在本机，不打印）。"""
    try:
        import server_mqtt as server_module
        path = str(server_module.RPC_CONFIG_PATH)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        if value:
            raw["client_private_key"] = str(value)
        else:
            raw.pop("client_private_key", None)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(raw, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return "ok"
    except Exception as error:
        return "error: %s: %s" % (type(error).__name__, error)


# Chaquopy 打进 APK 的只有 .pyc，inspect.getsource 读不到源码；
# 这里保留等价原文兜底：site-packages 热更新存在时仍优先用真实源码。
_WORKER_SNIPPET = '''def _screen_off_worker(appctx, host):
    """后台发一次关屏 HTTP：不等待、不关心成功，只留痕供排查。"""
    try:
        status, body = _http_get(host, SCREEN_OFF_PATH)
        _record("ok", "%s %s" % (status, body))
    except Exception as error:
        _record("error", error)
'''

_URL_SNIPPET = '''def _url(host, path):
    return "http://%s:%d%s" % (host, DEFAULT_PORT, path)
'''

_HTTP_SNIPPET = '''def _http_get(host, path, timeout=6):
    with urllib.request.urlopen(_url(host, path), timeout=timeout) as response:
        body = response.read(300).decode("utf-8", "replace")
        return int(response.status), body
'''

_TORCH_SNIPPET = '''def turn_off_torch(appctx):
    """关闭本机摄像头闪光灯（手电筒）。"""
    result = {"ok": False, "cameras": {}}
    try:
        from android.content import Context
        from android.hardware.camera2 import CameraCharacteristics

        manager = appctx.getSystemService(Context.CAMERA_SERVICE)
        if manager is None:
            result["error"] = "camera_manager_unavailable"
            return result
        for cam_id in list(manager.getCameraIdList()):
            try:
                chars = manager.getCameraCharacteristics(cam_id)
                if not chars.get(CameraCharacteristics.FLASH_INFO_AVAILABLE):
                    continue
                manager.setTorchMode(cam_id, False)
                result["cameras"][str(cam_id)] = "off"
            except Exception as error:
                result["cameras"][str(cam_id)] = "%s: %s" % (type(error).__name__, error)
        result["ok"] = True
    except Exception as error:
        result["error"] = "%s: %s" % (type(error).__name__, error)
    return result
'''

_SNIPPETS = {
    "_screen_off_worker": _WORKER_SNIPPET,
    "_url": _URL_SNIPPET,
    "_http_get": _HTTP_SNIPPET,
    "turn_off_torch": _TORCH_SNIPPET,
}


def _src_of(func):
    """优先取运行中函数的源码；APK 内只有 .pyc 时回退到内置原文。"""
    import inspect

    try:
        return inspect.getsource(func).rstrip()
    except Exception:
        name = getattr(func, "__name__", str(func))
        return _SNIPPETS.get(name, "# 源码不可读（%s）" % name).rstrip()


def code_preview():
    """图标点击时真正执行的代码原文，供设置页原样展示。"""
    parts = [
        "# ① 无阻塞发送关屏 HTTP（不等待、不关心成功）",
        "threading.Thread(target=_screen_off_worker, args=(appctx, host),",
        "                 daemon=True).start()",
        "",
        _src_of(_screen_off_worker),
        "",
        "SCREEN_OFF_PATH = %r" % SCREEN_OFF_PATH,
        'url = "http://%s:%d%s" % (host, ' + str(DEFAULT_PORT) + ', SCREEN_OFF_PATH)',
        "",
        _src_of(_url),
        "",
        _src_of(_http_get),
        "",
        "# ② 熄灭本机摄像头闪光灯",
        _src_of(turn_off_torch),
    ]
    return "\n".join(parts)
