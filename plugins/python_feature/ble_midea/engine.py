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
            info = {
                "running": curve is not None,
                "index": int(curve.get("active") or 0) if curve else 0,
                "count": len(curve.get("segments") or []) if curve else 0,
                "total": int(curve.get("total") or 0) if curve else 0,
                "segment_seconds": int(curve.get("segment_seconds") or 0) if curve else 0,
                "segment_elapsed": 0,
                "segment_remaining": 0,
                "total_elapsed": 0,
                "total_remaining": int((curve.get("total") or 0) * 60) if curve else 0,
                "segments": [list(item) for item in curve.get("segments") or []] if curve else [],
            }
            if curve and info["segment_seconds"]:
                now = time.monotonic()
                seg_total = float(info["segment_seconds"])
                seg_elapsed = max(0.0, min(seg_total, now - float(curve.get("segment_start") or 0.0)))
                total_elapsed = float(curve.get("elapsed_base") or 0.0) + seg_elapsed
                total_seconds = float(info["total"]) * 60.0
                info["segment_elapsed"] = int(seg_elapsed)
                info["segment_remaining"] = int(round(max(0.0, seg_total - seg_elapsed)))
                info["total_elapsed"] = int(total_elapsed)
                info["total_remaining"] = int(round(max(0.0, total_seconds - total_elapsed)))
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
            self.note("已断开")
            return
        if kind == "op":
            self._start_op(payload)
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
    def start_curve(self, segments):
        """启动多段温度曲线：88=关机，77=纯吹风，16-30=温度；模式全程保持不变。"""
        try:
            cleaned = []
            for item in segments or []:
                temp = _normalize_curve_temp(item[0])
                minutes = int(item[1])
                if temp is None:
                    return False
                if minutes < 1 or minutes > 99:
                    return False
                cleaned.append([temp, minutes])
        except Exception:
            cleaned = []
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
                self.curve = {
                    "segments": cleaned,
                    "index": 0,
                    "active": 0,
                    "next": time.monotonic(),
                    "mode": mode,
                    "in_fan": False,
                    "total": sum(item[1] for item in cleaned),
                }
        if not connected:
            self.set_error("尚未连接")
            return False
        self.note("曲线开始：共 %d 段，%d 分钟" % (
            len(cleaned), sum(item[1] for item in cleaned)))
        return True

    def stop_curve(self, message=None):
        """停止当前温度曲线；没有曲线在跑时返回 False。"""
        with self.lock:
            active = self.curve is not None
            self.curve = None
        if active:
            self.note(message or "温度曲线已停止")
        return active

    def _tick_curve(self, now):
        with self.lock:
            curve = self.curve
            if curve is None or self.phase != "biz" or now < curve["next"]:
                return
            index = int(curve["index"])
            segments = curve["segments"]
            if index >= len(segments):
                self.curve = None
                finished = True
                temp = minutes = 0
                prev_in_fan = False
                saved_mode = MODE_COOL
            else:
                finished = False
                temp, minutes = int(segments[index][0]), int(segments[index][1])
                if self.op is not None:
                    return
                prev_in_fan = bool(curve.get("in_fan"))
                saved_mode = int(curve.get("mode") or MODE_COOL)
                curve["index"] = index + 1
                curve["active"] = index + 1
                curve["next"] = now + minutes * 60.0
                curve["in_fan"] = temp == CURVE_FAN
                curve["segment_start"] = now
                curve["segment_seconds"] = minutes * 60
                curve["elapsed_base"] = sum(int(item[1]) for item in segments[:index]) * 60
        if finished:
            self.note("温度曲线已完成")
            return

        def mutate(ac):
            if temp == CURVE_FAN:
                ac.run_status = 1
                ac.mode = MODE_FAN
            elif temp == CURVE_OFF:
                if prev_in_fan:
                    ac.mode = saved_mode
                ac.run_status = 0
            else:
                if prev_in_fan:
                    ac.mode = saved_mode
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
        self._tick_curve(now)


