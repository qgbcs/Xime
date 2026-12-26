# @pkg 模块：协议引擎：后台线程串行执行握手/查询/控制
from .ac import ACState, CURVE_FAN, CURVE_OFF, MODE_COOL, MODE_FAN, QUERY_PROPS, WIND_AUTO, _normalize_curve_temp, build_control_frame, build_property_query, build_query_frame, clear_timing_fields, parse_angle_blocks, parse_property_reply, parse_property_values, parse_status_frame  # @pkg
from .base import _hex, _log, _post, _trace, queue, secrets, threading, time  # @pkg
from .frames import Handshake  # @pkg
from .kdf import create_keypair, derive_session_key  # @pkg
from .link import BleLink  # @pkg
# @pkg 分隔线（组装时整行剔除）
# ============================================================ 协议引擎（后台线程）

class Engine:
    """持有 BLE 链路与握手状态，串行执行握手/查询/控制。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.queue = queue.Queue()
        self.thread = None
        self.running = False
        self.ble = None
        self.context = None
        self.ui = None

        self.phase = ""
        self.hs = None
        self.advertis_data = None
        self.open_id6 = None
        self.order = 0
        self.ac = ACState()
        self.status = None
        self.op = None
        self.curve = None
        self.error = None
        self.logs = []
        self.devices = []
        self.scanning = False
        self.scan_left = 0
        self._auto_stamp = 0.0
        self._recv = b""
        self._next_send = 0.0
        self._tries = 0
        self._deadline = 0.0
        self._angle_due = 0.0
        self._angle_props = []
        self._state = {
            "connection": "idle",             # idle / connecting / connected
            "address": "",
            "device": "",
            "power": False,
            "mode": "cool",
            "temperature": 26.0,
            "fan": "auto",
            "up_down": False,
            "left_right": False,
            "wind_ud": 0,
            "wind_lr": 0,
            "indoor": None,
            "outdoor": None,
            "error": None,
            "timing": {"kind": "", "minutes": 0},
            "angle_ud": {"up": None, "down": None, "remember": None},
            "angle_lr": {"up": None, "down": None, "remember": None},
            "sleep": 0,
            "turbo": False,
            "eco": False,
            "elec_heat": False,
            "natural_wind": False,
            "power_save": False,
            "against_cool": False,
            "buzzer": True,
            "screen": None,
            "props": {},
        }

    # ---------------- 生命周期
    def start(self):
        with self.lock:
            if self.running:
                return
            self.running = True
        self.thread = threading.Thread(target=self._run, name="midea-engine", daemon=True)
        self.thread.start()

    def stop(self):
        with self.lock:
            self.running = False
        if self.ble is not None:
            try:
                self.ble.stop_scan()
            except Exception as error:
                _log("stop scan", error)
        self.put(("stop", None))

    def attach(self, context, ui_callback):
        self.context = context
        self.ui = ui_callback
        if self.ble is None and context is not None:
            self.ble = BleLink(context, self)

    def put(self, event):
        self.queue.put(event)

    # ---------------- 状态
    def snapshot(self):
        with self.lock:
            data = dict(self._state)
            data["logs"] = list(self.logs[-14:])
            data["scanning"] = self.scanning
            data["scan_left"] = self.scan_left
            data["devices"] = list(self.devices)
            curve = self.curve
            segments = [list(item) for item in (curve.get("segments") or [])] if curve else []
            total_minutes = sum(int(item[1]) for item in segments) if segments else 0
            info = {
                "running": curve is not None,
                "index": 0,
                "count": len(segments),
                "total": total_minutes,
                "segment_seconds": 0,
                "segment_elapsed": 0,
                "segment_remaining": 0,
                "total_elapsed": 0,
                "total_remaining": int(total_minutes * 60),
                "segments": segments,
                "current_temp": None,
                "position_minutes": 0.0,
                "started_at": float(curve.get("started_at") or 0.0) if curve else None,
            }
            if curve:
                pos = self._curve_position(curve, time.time())
                if pos is not None:
                    info["index"] = int(pos["index"]) + 1
                    info["segment_seconds"] = int(pos["segment_seconds"])
                    info["segment_elapsed"] = int(pos["segment_elapsed"])
                    info["segment_remaining"] = int(pos["segment_remaining"])
                    info["total_elapsed"] = int(pos["elapsed"])
                    info["total_remaining"] = int(max(0.0, float(pos["total_seconds"]) - float(pos["elapsed"])))
                    info["current_temp"] = pos["temp"]
                    info["position_minutes"] = float(pos["elapsed"]) / 60.0
                else:
                    info["total_remaining"] = 0
            data["curve"] = info
            return data

    def _publish(self):
        callback = self.ui
        if callback is not None:
            _post(callback)

    def note(self, message):
        with self.lock:
            self.logs.append("%s %s" % (time.strftime("%H:%M:%S"), message))
            if len(self.logs) > 80:
                del self.logs[:40]
        _trace(message)
        self._publish()

    def set_error(self, message):
        with self.lock:
            self._state["error"] = str(message)
        self.note("错误: %s" % message)

    def set_scanning(self, flag):
        with self.lock:
            self.scanning = bool(flag)
        self._publish()

    def set_scan_left(self, seconds):
        """扫描剩余秒数（界面实时倒计时）。"""
        with self.lock:
            self.scan_left = int(seconds or 0)
        self._publish()

    def set_timing(self, kind, minutes):
        """记录本地下发的定时设定（0xC0 状态帧不回传定时字段）。"""
        with self.lock:
            self._state["timing"] = {"kind": str(kind or ""), "minutes": int(minutes or 0)}

    def set_devices(self, devices):
        with self.lock:
            self.devices = list(devices)
        self._publish()

    def offer_auto_connect(self, address):
        """扫描到“已保存的自动连接设备”时立即发起连接，不用手动点连接。"""
        from .auto import _load_auto  # @pkg
        try:
            with self.lock:
                if self._state["connection"] != "idle":
                    return
                if time.time() - self._auto_stamp < 5.0:
                    return
                auto = _load_auto()
                if not auto or str(auto.get("address") or "").upper() != str(address).upper():
                    return
                self._auto_stamp = time.time()
            self.note("扫描到自动连接设备 %s，立即连接" % address)
            self.put(("connect", address))
        except Exception as error:
            _log("offer auto connect", error)

    def begin_handshake(self, item):
        with self.lock:
            self.phase = ""
            self.hs = None
            self.advertis_data = item["advertisData"]
            self.open_id6 = secrets.token_bytes(6)
            self.ac = ACState()
            self.status = None
            self.op = None
            self.curve = None
            self._recv = b""
            self._state.update({"connection": "connecting", "address": item["address"],
                                "device": item.get("name") or item["address"], "error": None,
                                "timing": {"kind": "", "minutes": 0}})
        self.note("开始连接 %s" % item["address"])

    def link_ready(self):
        self.put(("ready", None))

    def link_down(self, reason):
        self.put(("down", reason))

    def feed(self, payload):
        self.put(("bytes", payload))

    # ---------------- 后台循环
    def _run(self):
        while True:
            with self.lock:
                if not self.running:
                    return
            try:
                event = self.queue.get(timeout=0.05)
            except queue.Empty:
                event = None
            try:
                if event is not None:
                    self._handle(event)
                self._tick()
            except BaseException as error:
                _log("engine loop", error)

    def _handle(self, event):
        kind, payload = event
        if kind == "stop":
            if self.ble is not None:
                self.ble.close()
            with self.lock:
                self.phase = ""
                self.curve = None
                self._state["connection"] = "idle"
            return
        if kind == "ready":
            self._start_handshake()
            return
        if kind == "down":
            with self.lock:
                self.phase = ""
                self.op = None
                self.curve = None
                self._state["connection"] = "idle"
            self.note("链路断开: %s" % payload)
            self._publish()
            return
        if kind == "bytes":
            self._recv += payload
            self._split_frames()
            return
        if kind == "connect":
            self.put(("_connect_now", payload))
            return
        if kind == "_connect_now":
            if self.ble is not None:
                self.ble.connect(payload)
            return
        if kind == "disconnect":
            if self.ble is not None:
                self.ble.stop_scan()
                self.ble.close()
            with self.lock:
                self.phase = ""
                self.op = None
                self.curve = None
                self._state["connection"] = "idle"
            self._clear_curve_run()
            self._sync_curve_task(False)
            self.note("已断开")
            return
        if kind == "op":
            self._start_op(payload)
            return
        if kind == "curve_update":
            self._apply_curve_update(payload)
            return

    def _start_handshake(self):
        with self.lock:
            if self.advertis_data is None:
                return
            try:
                self.hs = Handshake(self.advertis_data, self.open_id6)
            except Exception as error:
                self.set_error("握手初始化失败: %s" % error)
                return
            self.phase = "c1"
            self._tries = 0
            self._next_send = time.monotonic() + 0.3
            self._deadline = time.monotonic() + 30.0
        self.note("开始握手")

    def _split_frames(self):
        frames = []
        with self.lock:
            buf = self._recv
            while True:
                index = -1
                for pos in range(0, max(0, len(buf) - 1)):
                    if buf[pos] == 0xAA and buf[pos + 1] == 0x55:
                        index = pos
                        break
                if index < 0:
                    self._recv = b""
                    break
                if index > 0:
                    buf = buf[index:]
                if len(buf) < 3:
                    self._recv = buf
                    break
                total = 2 + buf[2]
                if len(buf) < total:
                    self._recv = buf
                    break
                frames.append(buf[:total])
                buf = buf[total:]
            if not frames:
                self._recv = buf
        for frame in frames:
            self._on_frame(frame)

    def _on_frame(self, frame):
        with self.lock:
            hs = self.hs
            phase = self.phase
        if hs is None:
            return
        _trace("RX %s" % _hex(frame))
        try:
            info = hs.on_recv(frame)
        except Exception as error:
            _log("frame decode", error)
            return
        kind = info["kind"]
        if kind == "c1":
            if phase != "c1":
                return
            if info["result"] == 1:
                self._enter_biz()
            else:
                with self.lock:
                    self.phase = "c2"
                    self._tries = 0
                    self._next_send = time.monotonic()
                    self._c2_frame = hs.build_c2()
                self.note("收到 c1，进入 c2")
        elif kind == "c2":
            if phase != "c2":
                return
            peer = info.get("peer_pub64") or b""
            if len(peer) != 64:
                self.note("c2 公钥长度异常: %d" % len(peer))
                return
            try:
                private, public = create_keypair()
                session_key = derive_session_key(private, peer)
            except Exception as error:
                self.set_error("会话密钥派生失败: %s" % error)
                return
            with self.lock:
                hs.peer_pub64 = peer
                hs.my_pri, hs.my_pub64 = private, public
                hs.session_key = session_key
                self.phase = "c3"
                self._tries = 0
                self._next_send = time.monotonic()
                self._c3_frame = hs.build_c3()
            self.note("收到 c2，进入 c3")
        elif kind == "c3":
            if phase != "c3":
                return
            if info["result"] == 1:
                self._enter_biz()
            else:
                self.set_error("c3 result=0（sessionKey/advertisData 校验未过）")
                with self.lock:
                    self.phase = ""
                    self._state["connection"] = "idle"
        elif kind == "biz":
            body = info.get("biz_body") or b""
            angles = {}
            try:
                angles = parse_property_reply(body) or parse_angle_blocks(body)
            except Exception as error:
                _log("parse angle", error)
            props = {}
            try:
                props = parse_property_values(body)
            except Exception as error:
                _log("parse props", error)
            if props:
                self._apply_props(props)
            if angles:
                self._apply_angle(angles)
            status = None
            try:
                status = parse_status_frame(body)
            except Exception as error:
                if not angles and not props:
                    _log("parse status", error)
                    return
            if status is not None:
                self._apply_status(status)
            with self.lock:
                op = self.op
                if op is not None:
                    self.op = None
            if op is not None:
                self.note("操作完成: %s" % op.get("label", ""))
        elif kind == "sec_error":
            self.note("安全层错误帧")

    def _enter_biz(self):
        with self.lock:
            self.phase = "biz"
            self._state["connection"] = "connected"
            self.op = None
        self.note("握手完成，已连接")
        self._publish()
        # 0xC0 固定状态帧不含角度，握手后逐个属性发 0xB1 查询（失败只降级）
        self.queue_angle_query(2.0)
        self._start_op({"kind": "query", "label": "初始查询"})
        self._try_resume_saved_curve()

    def _apply_status(self, status):
        mode_name = status.get("mode_name") or "cool"
        wind_name = status.get("wind_name") or "auto"
        with self.lock:
            self.status = status
            self.ac.run_status = int(status.get("power") or 0)
            self.ac.mode = int(status.get("mode") or MODE_COOL)
            self.ac.temp_set = float(status.get("temp_set") or 26.0)
            if float(status.get("temp_set2") or 0) > 0:
                self.ac.temp_set2 = float(status["temp_set2"])
            self.ac.wind_speed = int(status.get("wind_speed") or WIND_AUTO)
            self.ac.eco_func = int(status.get("eco") or 0)
            self.ac.strong = int(status.get("strong") or 0)
            self.ac.elec_heat = int(status.get("elec_heat") or 0)
            self.ac.cosy_sleep_mode = int(status.get("sleep") or 0) & 3
            self.ac.natural_wind = int(status.get("natural_wind") or 0)
            self.ac.power_save = int(status.get("power_save") or 0)
            self.ac.against_cool = int(status.get("against_cool") or 0)
            self.ac.temp_mode_switch = 0
            self._state.update({
                "power": bool(status.get("power")),
                "mode": mode_name,
                "temperature": float(status.get("temp_set") or 26.0),
                "fan": wind_name,
                "up_down": bool(status.get("swing_ud")),
                "left_right": bool(status.get("swing_lr")),
                "wind_ud": int(status.get("wind_ud") or 0),
                "wind_lr": int(status.get("wind_lr") or 0),
                "indoor": status.get("temp_in"),
                "outdoor": status.get("temp_out"),
                "sleep": int(status.get("sleep") or 0),
                "turbo": bool(status.get("strong")),
                "eco": bool(status.get("eco")),
                "elec_heat": bool(status.get("elec_heat")),
                "natural_wind": bool(status.get("natural_wind")),
                "power_save": bool(status.get("power_save")),
                "against_cool": bool(status.get("against_cool")),
                "screen": int(status.get("screen") or 0),
                "error": None,
            })
        self._publish()

    def _apply_angle(self, angles):
        """记录设备回传的固定风向角度（0x79/0x7A 范围 + 0x09/0x0A 当前角度）。

        每帧只带一个属性，必须合并到已有字典；直接覆盖会让后到的空范围回包
        把先到的当前角度清空。解析失败不影响主流程。
        """
        with self.lock:
            for key in ("ud", "lr"):
                if key in angles:
                    current = dict(self._state.get("angle_" + key) or {})
                    current.update(angles[key])
                    self._state["angle_" + key] = current
        self._publish()

    def _apply_props(self, values):
        """记录 0xB1 回包里的属性值（防直吹 0x42/无风感 0x18/自清洁 0x39 等）。

        键为 "42/00" 这种 id/sub 形式；值为 None 表示机型不支持该属性（长度 0）。
        解析失败不影响主流程。
        """
        with self.lock:
            props = dict(self._state.get("props") or {})
            for (ident, sub), data in (values or {}).items():
                key = "%02X/%02X" % (int(ident) & 0xFF, int(sub) & 0xFF)
                props[key] = None if not data else int(data[0])
            self._state["props"] = props
        self._publish()

    def set_local(self, key, value):
        """本地乐观更新（0xC0 状态帧不一定回报的开关，如蜂鸣）。"""
        with self.lock:
            self._state[key] = value
        self._publish()

    # ---------------- 业务操作
    def request(self, mutate, label, payload_builder=None, **extra):
        spec = {"mutate": mutate, "label": label, "payload_builder": payload_builder}
        spec.update(extra)
        self.put(("op", spec))

    def _start_op(self, spec):
        with self.lock:
            if self.phase != "biz" or self.hs is None:
                self.set_error("尚未连接")
                return
            # 属性帧是 fire-and-forget（不占 op 槽、不重传），不受“上一个操作还在等回包”限制，
            # 否则握手后的初始查询期间点功能会被整条丢掉。
            if self.op is not None and not spec.get("fire_and_forget"):
                self.note("上一个操作还没结束，忽略: %s" % spec.get("label", ""))
                return
            try:
                if spec.get("kind") == "query":
                    payload = build_query_frame(self._next_order(), 0)
                elif spec.get("payload_builder") is not None:
                    # 属性帧（固定风向角度等）：直接构造 0xB0 帧，不经过 0x40 控制帧
                    payload = spec["payload_builder"](self._next_order())
                else:
                    mutate = spec.get("mutate")
                    if mutate is not None:
                        mutate(self.ac)
                    self.ac.order = self._next_order()
                    payload = build_control_frame(self.ac)
                    # 定时字段只随本次控制帧生效一次；之后重启/快捷方式/曲线等控制帧不能
                    # 再带着旧定时，否则每次开机都会把设备端倒计时重新武装成循环关机。
                    clear_timing_fields(self.ac)
            except Exception as error:
                self.set_error("构造帧失败: %s" % error)
                return
            if spec.get("fire_and_forget"):
                # 0xB0 属性帧空调不回包（实测 0x42 写 1/2 生效但无任何通知），占着 op 槽
                # 会让之后 30 秒内的操作全部被“上一个操作还没结束”挡掉：只写一帧，不建 op，
                # 过一秒用 0xB1 查一次该属性刷新回显。
                hs = self.hs
                ble = self.ble
                frame = None
                try:
                    if hs is not None:
                        frame = hs.build_biz(payload)
                except Exception as error:
                    self.set_error("加密失败: %s" % error)
                    return
                if frame is None or ble is None:
                    self.set_error("链路不可用")
                    return
                _trace("TX(ff) %s" % _hex(frame))
                if not ble.write(frame):
                    self.set_error("写入失败（链路断开）")
                    return
                for prop in spec.get("query_props") or ():
                    if prop not in self._angle_props:
                        self._angle_props.append(prop)
                self._angle_due = time.monotonic() + 1.0
                self.note("已下发: %s" % spec.get("label", ""))
                return
            self.op = {"payload": payload, "label": spec.get("label", ""), "tries": 0,
                       "next": time.monotonic(), "deadline": time.monotonic() + 30.0}
        self._send_op()

    def _next_order(self):
        self.order = self.order % 255 + 1
        return self.order

    def queue_angle_query(self, delay=0.0):
        """把角度属性查询排进发送队列：一次带 4 个属性的 0xB1 设备不回包，只能逐个发。"""
        try:
            with self.lock:
                self._angle_props = list(QUERY_PROPS)
                self._angle_due = time.monotonic() + float(delay or 0.0)
        except Exception as error:
            _log("queue angle query", error)

    # ---------------- 温度曲线
    def _clean_curve_segments(self, segments):
        try:
            cleaned = []
            for item in segments or []:
                temp = _normalize_curve_temp(item[0])
                minutes = int(item[1])
                if temp is None or minutes < 1 or minutes > 99:
                    return None
                cleaned.append([temp, minutes])
            return cleaned or None
        except Exception:
            return None

    def _curve_position(self, curve, now):
        """按墙上时钟计算当前位于哪一段及段内进度；已结束返回 None。"""
        try:
            segments = curve.get("segments") or []
            if not segments:
                return None
            started_at = float(curve.get("started_at") or 0.0)
            elapsed = max(0.0, float(now) - started_at)
            total_seconds = float(sum(int(item[1]) for item in segments) * 60)
            if elapsed >= total_seconds:
                return None
            cum = 0.0
            for index, item in enumerate(segments):
                seg_seconds = float(int(item[1]) * 60)
                if elapsed < cum + seg_seconds or index == len(segments) - 1:
                    seg_elapsed = max(0.0, min(seg_seconds, elapsed - cum))
                    return {
                        "elapsed": elapsed,
                        "index": index,
                        "temp": item[0],
                        "minutes": int(item[1]),
                        "segment_start": cum,
                        "segment_seconds": seg_seconds,
                        "segment_elapsed": seg_elapsed,
                        "segment_remaining": max(0.0, seg_seconds - seg_elapsed),
                        "total_seconds": total_seconds,
                    }
                cum += seg_seconds
        except Exception as error:
            _log("curve position", error)
        return None

    def _curve_run_path(self):
        import os
        base = None
        try:
            import runtime_pip
            base = getattr(runtime_pip, "FILES_DIR", None)
        except Exception:
            pass
        if not base:
            try:
                context = self.context
                if context is not None:
                    base = context.getFilesDir().getAbsolutePath()
            except Exception:
                pass
        if not base:
            try:
                base = os.path.dirname(os.path.abspath(__file__))
            except Exception:
                base = "."
        return os.path.join(str(base), "midea_curve_run.json")

    def _save_curve_run(self):
        try:
            import json, os
            path = self._curve_run_path()
            with self.lock:
                curve = self.curve
                if curve is None:
                    payload = {"running": False}
                else:
                    payload = {
                        "running": True,
                        "segments": [list(item) for item in curve.get("segments") or []],
                        "started_at": float(curve.get("started_at") or 0.0),
                        "mode": int(curve.get("mode") or MODE_COOL),
                        "in_fan": bool(curve.get("in_fan")),
                        "index": int(curve.get("index") or 0),
                        "active": int(curve.get("active") or 0),
                        "device": str(self._state.get("address") or ""),
                        "last_sync": time.time(),
                    }
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            os.replace(tmp, path)
            return True
        except Exception as error:
            _log("save curve run", error)
            return False

    def _clear_curve_run(self):
        try:
            import os
            path = self._curve_run_path()
            if os.path.exists(path):
                os.remove(path)
        except Exception as error:
            _log("clear curve run", error)

    def load_curve_run(self):
        try:
            import json, os
            path = self._curve_run_path()
            if not os.path.exists(path):
                return None
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict) or not data.get("running"):
                return None
            cleaned = self._clean_curve_segments(data.get("segments") or [])
            started_at = float(data.get("started_at") or 0.0)
            if not cleaned or started_at <= 0:
                return None
            mode = int(data.get("mode") or MODE_COOL)
            if mode <= 0:
                mode = MODE_COOL
            return {
                "segments": cleaned,
                "started_at": started_at,
                "mode": mode,
                "in_fan": bool(data.get("in_fan")),
                "device": str(data.get("device") or ""),
            }
        except Exception as error:
            _log("load curve run", error)
            return None

    def save_curve_run(self):
        self._save_curve_run()
        self._sync_curve_task(True)

    def clear_curve_run(self):
        self._clear_curve_run()
        self._sync_curve_task(False)

    def sync_curve_task(self, enabled):
        self._sync_curve_task(enabled)

    def _sync_curve_task(self, enabled):
        """曲线运行时才登记 10 分钟 watchdog 任务，停止后立即移除，不影响主流程。"""
        try:
            import task_manager
            tid = "midea_curve_watchdog"
            existing = task_manager.list_tasks()
            if enabled:
                if tid not in existing:
                    task_manager.add_task(
                        tid,
                        interval=600,
                        code="import feature_midea\nprint(feature_midea.curve_watchdog())",
                        group="midea",
                        timeout=90,
                        retry=1,
                        catchup=True,
                    )
            else:
                if tid in existing:
                    task_manager.remove_task(tid)
        except Exception as error:
            _log("curve task sync", error)

    def start_curve(self, segments):
        """启动多段温度曲线：88=关机，77=纯吹风，16-30=温度；模式全程保持不变。"""
        cleaned = self._clean_curve_segments(segments)
        if not cleaned:
            self.set_error("曲线为空或格式不合法")
            return False
        with self.lock:
            if self.phase != "biz":
                connected = False
                mode = MODE_COOL
            else:
                connected = True
                mode = int(getattr(self.ac, "mode", MODE_COOL) or MODE_COOL)
                if mode <= 0:
                    mode = MODE_COOL
                self.curve = {
                    "segments": cleaned,
                    "started_at": time.time(),
                    "index": 0,
                    "active": 0,
                    "mode": mode,
                    "in_fan": False,
                    "applied_index": -1,
                    "applied_temp": None,
                    "total": sum(int(item[1]) for item in cleaned),
                }
        if not connected:
            self.set_error("尚未连接")
            return False
        self._save_curve_run()
        self._sync_curve_task(True)
        self._sync_curve_timing(sum(int(item[1]) for item in cleaned))
        self.note("曲线开始：共 %d 段，%d 分钟" % (
            len(cleaned), sum(int(item[1]) for item in cleaned)))
        self._publish()
        return True

    def _sync_curve_timing(self, minutes):
        """曲线兼底定时：取消设备端旧定时，再把曲线总长度设成定时关机。

        这样即使手机中途失联，空调也会自己关（不靠 App 活着）。
        """
        try:
            from .ui import _apply_timing  # @pkg
            minutes = int(minutes or 0)
            if minutes <= 0:
                return False

            def mutate(ac):
                _apply_timing(ac, "off", min(1440, minutes))

            self.request(mutate, "曲线兼底定时 %d 分钟" % minutes)
            return True
        except Exception as error:
            _log("curve timing", error)
            return False

    def _clear_curve_timing(self):
        """手动停曲线/关机时撤掉兼底定时，避免过一会儿又自动关机。"""
        try:
            from .ui import _apply_timing  # @pkg

            def mutate(ac):
                _apply_timing(ac, "clear", 0)

            self.request(mutate, "取消定时")
            return True
        except Exception as error:
            _log("curve timing clear", error)
            return False

    def stop_curve(self, message=None):
        """停止当前温度曲线并清理持久化/watchdog；没有曲线在跑时返回 False。"""
        with self.lock:
            active = self.curve is not None
            self.curve = None
        self._clear_curve_run()
        self._sync_curve_task(False)
        if active:
            self._clear_curve_timing()
            self.note(message or "温度曲线已停止")
            self._publish()
        return active

    def update_curve(self, segments):
        """运行中动态修改曲线；由引擎线程按红点之后的时间重新映射并实时生效。"""
        try:
            self.put(("curve_update", [list(item) for item in segments or []]))
            return True
        except Exception as error:
            _log("update curve queue", error)
            return False

    def _apply_curve_update(self, segments):
        cleaned = self._clean_curve_segments(segments)
        if not cleaned:
            return False
        finish = False
        with self.lock:
            curve = self.curve
            if curve is None or self.phase != "biz":
                return False
            curve["segments"] = cleaned
            curve["total"] = sum(int(item[1]) for item in cleaned)
            pos = self._curve_position(curve, time.time())
            if pos is None:
                self.curve = None
                finish = True
            else:
                if (int(curve.get("applied_index", -1)) != int(pos["index"])
                        or curve.get("applied_temp") != pos["temp"]):
                    curve["applied_index"] = -1
                    curve["applied_temp"] = None
                curve["index"] = int(pos["index"])
                curve["active"] = int(pos["index"]) + 1
        if finish:
            self._clear_curve_run()
            self._sync_curve_task(False)
            self.note("温度曲线已结束（缩短后越过当前进度）")
            self._publish()
            return True
        self._save_curve_run()
        self._sync_curve_task(True)
        return True

    def resume_curve(self, state):
        """进程重启/断线重连后按持久化状态恢复曲线；已过期则清理。"""
        try:
            if not isinstance(state, dict):
                return False
            cleaned = self._clean_curve_segments(state.get("segments") or [])
            started_at = float(state.get("started_at") or 0.0)
            if not cleaned or started_at <= 0:
                return False
            now = time.time()
            total_seconds = sum(int(item[1]) for item in cleaned) * 60.0
            if now - started_at >= total_seconds:
                self._clear_curve_run()
                self._sync_curve_task(False)
                return False
            mode = int(state.get("mode") or MODE_COOL)
            if mode <= 0:
                mode = MODE_COOL
            with self.lock:
                if self.phase != "biz":
                    return False
                self.curve = {
                    "segments": cleaned,
                    "started_at": started_at,
                    "mode": mode,
                    "in_fan": bool(state.get("in_fan")),
                    "index": 0,
                    "active": 0,
                    "applied_index": -1,
                    "applied_temp": None,
                    "total": sum(int(item[1]) for item in cleaned),
                }
            self._sync_curve_task(True)
            self._save_curve_run()
            self.note("恢复温度曲线：共 %d 段" % len(cleaned))
            self._publish()
            return True
        except Exception as error:
            _log("resume curve", error)
            return False

    def _try_resume_saved_curve(self):
        try:
            with self.lock:
                if self.curve is not None:
                    return False
            state = self.load_curve_run()
            if not state:
                return False
            return self.resume_curve(state)
        except Exception as error:
            _log("try resume curve", error)
            return False

    def _tick_curve(self, now=None):
        if now is None:
            now = time.time()
        finished = False
        need_apply = False
        temp = 0
        minutes = 0
        index = 0
        segments = []
        prev_in_fan = False
        need_power = True
        saved_mode = MODE_COOL
        with self.lock:
            curve = self.curve
            if curve is None:
                return
            if self.phase != "biz" or self.op is not None:
                return
            pos = self._curve_position(curve, now)
            if pos is None:
                self.curve = None
                finished = True
            else:
                segments = [list(item) for item in (curve.get("segments") or [])]
                index = int(pos["index"])
                temp = pos["temp"]
                minutes = int(pos["minutes"])
                need_apply = (int(curve.get("applied_index", -1)) != index
                              or curve.get("applied_temp") != temp)
                curve["index"] = index
                curve["active"] = index + 1
                if need_apply:
                    prev_in_fan = bool(curve.get("in_fan"))
                    saved_mode = int(curve.get("mode") or MODE_COOL)
                    # 只有开头一段和“关机段之后那一段”需要发开机；
                    # 纯温度/吹风的连续曲线中间不再反复发开机
                    prev_temp = segments[index - 1][0] if index > 0 else None
                    need_power = bool(index == 0 or prev_temp == CURVE_OFF)
                    curve["in_fan"] = temp == CURVE_FAN
                    curve["applied_index"] = index
                    curve["applied_temp"] = temp
                    curve["segment_seconds"] = int(pos["segment_seconds"])
                    curve["segment_start"] = now - float(pos["segment_elapsed"])
                    curve["elapsed_base"] = int(pos["segment_start"])
        if finished:
            self._clear_curve_run()
            self._sync_curve_task(False)
            self.note("温度曲线已完成")
            self._publish()
            return
        if not need_apply:
            return

        def mutate(ac):
            if prev_in_fan:
                ac.mode = saved_mode
            if temp == CURVE_FAN:
                if need_power:
                    ac.run_status = 1
                ac.mode = MODE_FAN
            elif temp == CURVE_OFF:
                ac.run_status = 0
            else:
                if need_power:
                    ac.run_status = 1
                ac.temp_set = float(temp)
                ac.temp_set2 = float(temp)

        if temp == CURVE_OFF:
            desc = "关"
        elif temp == CURVE_FAN:
            desc = "风"
        else:
            desc = "%d℃" % temp
        label = "曲线 %d/%d %s %d分" % (index + 1, len(segments), desc, minutes)
        self._start_op({"mutate": mutate, "label": label, "payload_builder": None})
        self._save_curve_run()
        self._sync_curve_task(True)

    def send_raw(self, payload):
        """直接写一帧业务数据：不进 op 队列、不重传，失败只记日志（不污染主流程）。"""
        try:
            with self.lock:
                hs = self.hs
                phase = self.phase
            if hs is None or phase != "biz" or self.ble is None:
                return False
            frame = hs.build_biz(payload)
            _trace("TX(raw) %s" % _hex(frame))
            return bool(self.ble.write(frame))
        except Exception as error:
            _log("send raw", error)
            return False

    def _send_op(self):
        with self.lock:
            op = self.op
            hs = self.hs
        if op is None or hs is None or self.ble is None:
            return
        try:
            frame = hs.build_biz(op["payload"])
        except Exception as error:
            self.set_error("加密失败: %s" % error)
            return
        _trace("TX %s" % _hex(frame))
        if not self.ble.write(frame):
            self.set_error("写入失败（链路断开）")
            return
        with self.lock:
            op["tries"] += 1
            op["next"] = time.monotonic() + 3.0

    # ---------------- 定时重发
    def _tick(self):
        now = time.monotonic()
        with self.lock:
            phase = self.phase
            due = now >= self._next_send
            op = self.op
        if phase == "c1" and due:
            with self.lock:
                if self._tries >= 15:
                    self.set_error("握手超时（c1 无响应）")
                    self.phase = ""
                    self._state["connection"] = "idle"
                    return
                self._tries += 1
                self._next_send = now + 1.5
                hs = self.hs
            if hs is not None and self.ble is not None:
                self.ble.write(hs.build_c1())
        elif phase == "c2" and due:
            with self.lock:
                if self._tries >= 8:
                    self.set_error("握手超时（c2 无响应）")
                    self.phase = ""
                    self._state["connection"] = "idle"
                    return
                self._tries += 1
                self._next_send = now + 1.2
                frame = getattr(self, "_c2_frame", None)
            if frame is not None and self.ble is not None:
                self.ble.write(frame)
        elif phase == "c3" and due:
            with self.lock:
                if self._tries >= 8:
                    self.set_error("握手超时（c3 无响应）")
                    self.phase = ""
                    self._state["connection"] = "idle"
                    return
                self._tries += 1
                self._next_send = now + 1.2
                frame = getattr(self, "_c3_frame", None)
            if frame is not None and self.ble is not None:
                self.ble.write(frame)
        if phase == "biz" and self._angle_props and now >= self._angle_due:
            with self.lock:
                props = self._angle_props.pop(0)
                self._angle_due = now + 0.35
            self.send_raw(build_property_query([props]))
        if op is not None and now >= op["next"]:
            if op["tries"] >= 4 or now >= op["deadline"]:
                with self.lock:
                    self.op = None
                self.set_error("业务无回包: %s" % op.get("label", ""))
            else:
                self._send_op()
        if self.curve is not None:
            self._tick_curve()


