# -*- coding: utf-8 -*-
"""ble_rpc.py - 手机侧 BLE RPC 服务端（与 ESP32 ble_rpc.py 默认协议一致）。

与 ESP32 侧 ble_rpc.py 共用同一套 unified 底层约定：
- 128-bit Service/RX/TX UUID（6d713a20-... / 6d713a21-... / 6d713a22-...）
- 4 字节大端长度分帧（复用 feature_ble）
- UTF-8 JSON envelope：
    request  = {"id": 1, "code": "...", "timeout": 8}
    response = {"id": 1, "ok": true, "r": "...", "stdout": "...",
                "error": null, "elapsed_ms": 120}

对外接口与 ESP32 侧服务端保持一致：
    serve(name=None, executor_mode="dedicated", max_request=..., max_response=...)
    stop()
    status()
同时保留 start() 作为 serve() 的兼容别名。

默认使用独立 PythonExecutor，避免阻塞 MQTT/HTTP 主 RPC；可显式传
executor_mode="shared_mqtt" 复用 app.mqtt_server.executor。
"""
import json
import threading
import time
import traceback

import feature_ble as ble
import rpc_executor

SERVICE_UUID = "6d713a20-2b7e-4f1a-9f0d-6c1f2a3b4c5d"
RX_UUID = "6d713a21-2b7e-4f1a-9f0d-6c1f2a3b4c5d"
TX_UUID = "6d713a22-2b7e-4f1a-9f0d-6c1f2a3b4c5d"
MAX_REQUEST = 16384
MAX_RESPONSE = 16384


class BleRpcServer:
    def __init__(self):
        self._stop = threading.Event()
        self._thread = None
        self.running = False
        self.name = ""
        self.count = 0
        self.errors = 0
        self.last = None
        self.last_error = None
        self.started_at = None
        self.executor_mode = "dedicated"
        self.executor = None
        self.max_request = MAX_REQUEST
        self.max_response = MAX_RESPONSE
        self.events = []

    def _pick_executor(self, mode):
        self.executor_mode = mode
        if mode == "shared_mqtt":
            try:
                import app
                ex = getattr(getattr(app, "mqtt_server", None), "executor", None)
                if ex is not None:
                    return ex
            except Exception:
                pass
            self.executor_mode = "dedicated"
        return rpc_executor.PythonExecutor(globals={"__name__": "__ble_rpc__"})

    def serve(self, name=None, executor_mode="dedicated", max_request=MAX_REQUEST,
              max_response=MAX_RESPONSE, profile="unified", adv_us=None):
        prof = str(profile or "unified").strip().lower()
        if prof not in ("unified", "phone", "ble"):
            raise ValueError("phone ble_rpc only supports unified profile: %r" % (profile,))
        if self.running:
            return self.status()
        self.name = str(name) if name else "PHONE-BLE-RPC"
        self.max_request = int(max_request)
        self.max_response = int(max_response)
        self.executor = self._pick_executor(executor_mode)
        self._stop.clear()
        if not ble.start_server(SERVICE_UUID, RX_UUID, TX_UUID):
            raise RuntimeError("feature_ble.start_server failed: %r" % (ble.status(),))
        self.running = True
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._loop, name="ble-rpc-server", daemon=True)
        self._thread.start()
        return self.status()

    def stop(self):
        self._stop.set()
        self.running = False
        try:
            ble.stop()
        except Exception:
            pass
        return self.status()

    def status(self):
        ble_st = ble.status()
        peer = ble_st.get("peer") or None
        return {
            "serve": self.running,
            "running": self.running,
            "name": self.name,
            "srv_profile": "unified",
            "srv_conn": peer,
            "srv_mtu": ble_st.get("mtu"),
            "srv_count": self.count,
            "srv_err": self.errors,
            "srv_last": self.last,
            "srv_log": self.last_error,
            "executor_mode": self.executor_mode,
            "count": self.count,
            "errors": self.errors,
            "last": self.last,
            "last_error": self.last_error,
            "started_at": self.started_at,
            "max_request": self.max_request,
            "max_response": self.max_response,
            "events": self.events[-20:],
            "ble": ble_st,
        }

    def _loop(self):
        while not self._stop.is_set():
            try:
                events = ble.poll(50)
                for event in events:
                    if event.get("t") != "msg":
                        self.events.append(event)
                        if len(self.events) > 100:
                            del self.events[:50]
                        continue
                    data = bytes.fromhex(event.get("hex") or "")
                    self._dispatch(data)
            except Exception:
                self.last_error = traceback.format_exc()[-600:]
                self.errors += 1
            time.sleep(0.02)

    def _dispatch(self, data):
        req_id = None
        try:
            if len(data) > self.max_request:
                resp = {
                    "id": None,
                    "ok": False,
                    "r": None,
                    "stdout": "",
                    "error": "request too large: %d > %d" % (len(data), self.max_request),
                }
                self._send(resp)
                return
            req = json.loads(data.decode("utf-8"))
            req_id = req.get("id")
            code = req.get("code") or ""
            timeout = float(req.get("timeout") or 8)
            if not isinstance(code, str) or not code.strip():
                raise ValueError("code is required")
            t0 = time.time()
            result = self.executor.execute(code, format_result=True, timeout=timeout)
            resp = {
                "id": req_id,
                "ok": bool(result.get("ok")),
                "r": result.get("r"),
                "stdout": result.get("stdout") or "",
                "error": result.get("error"),
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
            }
            if result.get("still_running"):
                resp["still_running"] = True
        except Exception:
            resp = {
                "id": req_id,
                "ok": False,
                "r": None,
                "stdout": "",
                "error": traceback.format_exc()[-600:],
            }
        self.count += 1
        if not resp.get("ok"):
            self.errors += 1
        self._send(resp)

    def _send(self, resp):
        try:
            body = json.dumps(resp, ensure_ascii=False, default=str).encode("utf-8")
            if len(body) > self.max_response:
                resp["r"] = str(resp.get("r"))[:1000]
                resp["stdout"] = (resp.get("stdout") or "")[:1000]
                resp["error"] = "response truncated (%d bytes)" % len(body)
                resp["truncated"] = True
                body = json.dumps(resp, ensure_ascii=False, default=str).encode("utf-8")
            self.last = resp
            ble.send_bytes(body)
        except Exception:
            self.last_error = traceback.format_exc()[-600:]


_srv = None


def serve(name=None, executor_mode="dedicated", max_request=MAX_REQUEST,
          max_response=MAX_RESPONSE, profile="unified", adv_us=None):
    global _srv
    if _srv is None:
        _srv = BleRpcServer()
    return _srv.serve(name=name, executor_mode=executor_mode,
                      max_request=max_request, max_response=max_response,
                      profile=profile, adv_us=adv_us)


def start(name=None, executor_mode="dedicated", max_request=MAX_REQUEST,
          max_response=MAX_RESPONSE, profile="unified", adv_us=None):
    return serve(name=name, executor_mode=executor_mode, max_request=max_request,
                 max_response=max_response, profile=profile, adv_us=adv_us)


def stop():
    if _srv is not None:
        return _srv.stop()
    return None


def status():
    if _srv is None:
        return {"serve": False, "running": False, "srv_profile": "unified",
                "ble": ble.status()}
    return _srv.status()
