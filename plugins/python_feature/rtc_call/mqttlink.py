# @pkg 模块：复用进程内 MQTT（server_mqtt.gms.mqtt_net）发 RPC，不新建连接
from .base import _log  # @pkg
# @pkg 分隔线（组装时整行剔除）
"""按 topic 向对端发一次 RPC。

照抄 app/src/main/python/feature_shortcut.py 的成熟做法（chaquopy 里没有
client_mqtt，只能复用已启动的 MQTTServer.mqtt_net）：
- 回复 topic 上的帧只做 RPC 匹配，绝不转给 server.handle_message，
  否则无 code 帧会被当成请求再回一包，形成自激环；
- 复用同一份 _xime_shared_rpc 状态：与 feature_shortcut 共享 handler，
  谁先装谁装，另一家直接用，不重复插拦截层；
- 任何异常只记日志并返回 ok=False，绝不影响主流程。
"""
import threading
import time

REPLY_TOPIC_FALLBACK = "sys/device/response"

_SHARED_LOCK = threading.RLock()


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
        state = {"original": None, "pending": {}, "reply_topics": set(),
                 "chained": False}

        def _dispatch(topic, data, rx_broker=None):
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
            add_handler("xime_shared_rpc", _dispatch, front=True)
            state["chained"] = True
        else:
            state["original"] = net.message_callback
            net.set_on_message(_dispatch)
        try:
            net._xime_shared_rpc = state
        except Exception as error:
            _log("pin shared rpc state", error)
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


def shared_rpc(topic, code, timeout=8.0):
    """按 topic 发一次 RPC，返回回包 dict（失败时 ok=False，不抛）。"""
    topic = str(topic or "").strip()
    if not topic:
        return {"ok": False, "error": "topic 为空"}
    server = _server()
    if server is None or getattr(server, "mqtt_net", None) is None:
        return {"ok": False, "error": "本机 MQTT 未启动（gms 不可用）"}
    try:
        from multi_mqtt import get_req_id
    except Exception as error:
        return {"ok": False, "error": "multi_mqtt 不可用: %s" % error}
    try:
        from rpc_executor import utc_ms
    except Exception:
        utc_ms = lambda: int(time.time() * 1000)

    net = server.mqtt_net
    reply_topic = getattr(server, "reply_topic", REPLY_TOPIC_FALLBACK) or REPLY_TOPIC_FALLBACK
    if reply_topic == getattr(server, "request_topic", None):
        return {"ok": False, "error": "reply_topic 与 request_topic 相同"}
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
        if not event.wait(float(timeout)):
            return {"ok": False, "error": "RPC 超时（对端 %s 无响应）" % topic}
        return pending["response"] or {"ok": False, "error": "空回包"}
    except Exception as error:
        _log("shared_rpc", error)
        return {"ok": False, "error": str(error)}
    finally:
        with _SHARED_LOCK:
            state["pending"].pop(base_req_id, None)
