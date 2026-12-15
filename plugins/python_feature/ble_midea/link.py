# @pkg 模块：BleLink：扫描、GATT 连接与事件轮询
from .base import _SCAN_SECONDS, _ble, _log, threading, time  # @pkg
from .bridge import _MIDEA_COMPANY_ID, _bridge, _bridge_class, _bridge_loaded, _sdk_int  # @pkg
# @pkg 分隔线（组装时整行剔除）
class BleLink:
    """扫描 + GATT 连接：Android 回调在 Java 桥里，这里轮询字符串事件。"""

    def __init__(self, context, engine):
        self.context = context
        self.engine = engine
        self.devices = {}
        self.ready = False
        self.scanning = False
        self.closed = False
        self._lock = threading.RLock()
        self._bridge_ok = None
        self._poll_stop = False
        self._poller = None
        self._scan_deadline = 0.0
        self._scan_publish = 0.0

    # ---------------- 权限
    def missing_permissions(self):
        wanted = []
        if _sdk_int() >= 31:
            wanted = ["android.permission.BLUETOOTH_SCAN", "android.permission.BLUETOOTH_CONNECT"]
        else:
            wanted = ["android.permission.ACCESS_FINE_LOCATION"]
        missing = []
        for name in wanted:
            try:
                if int(self.context.checkSelfPermission(name)) != 0:
                    missing.append(name)
            except Exception as error:
                _log("checkSelfPermission", error)
        return missing

    def request_permissions(self):
        missing = self.missing_permissions()
        if not missing:
            return True
        try:
            self.context.requestPermissions(missing, 0x4D42)
        except Exception as error:
            _log("requestPermissions", error)
        return False

    # ---------------- Java 桥
    def _ensure_bridge(self):
        if self._bridge_ok is None:
            try:
                _bridge_class()
                self._bridge_ok = True
            except Exception as error:
                _log("load midea_bridge", error)
                self._bridge_ok = False
                self.engine.set_error("BLE 桥加载失败: %s" % error)
        return bool(self._bridge_ok)

    def _ensure_poller(self):
        """轮询线程放在 feature_midea_ble 里：reload 后不再多开线程，事件只给当前实例。"""
        if _ble is not None:
            _ble.bind(self)
            _ble.ensure_poller()
            return
        if self._poller is not None and self._poller.is_alive():
            return
        self._poll_stop = False
        self._poller = threading.Thread(target=self._poll_loop, daemon=True)
        self._poller.start()

    def _poll_loop(self):
        while not self._poll_stop:
            self.poll_tick()
            time.sleep(0.05)

    def poll_tick(self):
        """搬空扫描/事件/通知队列并推进扫描倒计时（由持久线程每 50ms 调一次）。"""
        try:
            for _ in range(80):
                line = _bridge("pollScan")
                if not line:
                    break
                self._on_scan_line(str(line))
            for _ in range(80):
                line = _bridge("pollEvent")
                if not line:
                    break
                self._on_event_line(str(line))
            for _ in range(80):
                line = _bridge("pollNotification")
                if not line:
                    break
                self.engine.feed(bytes.fromhex(str(line)))
            self._scan_tick()
        except Exception as error:
            _log("ble poll", error)

    # ---------------- 扫描
    def start_scan(self):
        if not self._ensure_bridge():
            return False
        if not self.request_permissions():
            self.engine.set_error("正在申请蓝牙/定位权限，授权后再点扫描")
            return False
        self.stop_scan()
        self.devices.clear()
        self.engine.set_devices(self.device_list())
        self.engine.set_scanning(True)
        try:
            accepted = bool(_bridge("startScan", self.context))
        except Exception as error:
            _log("startScan", error)
            accepted = False
        if not accepted:
            self.engine.set_scanning(False)
            return False
        self.scanning = True
        self.closed = False
        self._scan_deadline = time.time() + _SCAN_SECONDS
        self._scan_publish = 0.0
        self.engine.set_scan_left(_SCAN_SECONDS)
        self.engine.note("开始扫描（%d 秒）" % int(_SCAN_SECONDS))
        self._ensure_poller()
        return True

    def _scan_tick(self):
        """扫描倒计时：每 0.5 秒把剩余秒数推到界面，到点自动停止，避免长扫描被系统降频。"""
        if not self.scanning:
            return
        now = time.time()
        left = self._scan_deadline - now
        if left <= 0:
            self.scanning = False
            self.engine.set_scanning(False)
            self.engine.set_scan_left(0)
            try:
                _bridge("stopScan")
            except Exception as error:
                _log("stopScan", error)
            self.engine.note("扫描结束：发现 %d 台设备" % len(self.devices))
            return
        if now - self._scan_publish >= 0.5:
            self._scan_publish = now
            self.engine.set_scan_left(int(left + 0.999))

    def stop_scan(self):
        self.scanning = False
        self._scan_deadline = 0.0
        self.engine.set_scanning(False)
        self.engine.set_scan_left(0)
        if not _bridge_loaded():
            return
        try:
            _bridge("stopScan")
        except Exception as error:
            _log("stopScan", error)

    def _on_scan_line(self, line):
        try:
            parts = line.split("|")
            if len(parts) < 3:
                return
            address = parts[0]
            rssi = int(parts[1])
            raw_hex = parts[2]
            raw = bytes.fromhex(raw_hex) if raw_hex else b""
            payload = _longest_manufacturer(raw, _MIDEA_COMPANY_ID)
            if not payload or payload[0] != 0x01:
                return
            previous = self.devices.get(address)
            if previous is not None and len(previous["payload"]) >= len(payload):
                return
            self.devices[address] = {
                "address": address,
                "name": "",
                "rssi": rssi,
                "payload": payload,
                "advertisData": _build_advertis_data(payload, address),
            }
            self.engine.set_devices(self.device_list())
            self.engine.offer_auto_connect(address)
        except Exception as error:
            _log("scan parse", error)

    def _on_event_line(self, line):
        kind, _, detail = line.partition("|")
        if kind == "ready":
            self.ready = True
            self.engine.link_ready()
            return
        if kind == "scanfail":
            self.engine.set_error("扫描失败 code=%s" % detail)
            self.stop_scan()
            return
        if kind == "write":
            self.engine.note("写入失败 status=%s" % detail)
            return
        if kind == "down":
            self.ready = False
            self.engine.link_down(detail or "连接已断开")
            return
        if kind == "error":
            self.ready = False
            self.engine.link_down(detail or "蓝牙错误")
            return

    def device_list(self):
        items = sorted(self.devices.values(), key=lambda item: -item["rssi"])
        return [{"address": item["address"], "name": item["name"], "rssi": item["rssi"],
                 "payload_len": len(item["payload"]),
                 "handshakable": item["advertisData"] is not None} for item in items]

    # ---------------- 连接
    def connect(self, address):
        item = self.devices.get(address)
        if item is None:
            self.engine.set_error("设备不在扫描列表里: %s" % address)
            return False
        if item["advertisData"] is None:
            self.engine.set_error("该设备广播数据不完整，无法握手")
            return False
        if not self._ensure_bridge():
            return False
        self.stop_scan()
        try:
            _bridge("close")
        except Exception as error:
            _log("bridge close", error)
        self.closed = False
        self.ready = False
        self.engine.begin_handshake(item)
        self._ensure_poller()
        try:
            accepted = bool(_bridge("connect", self.context, address))
        except Exception as error:
            _log("bridge connect", error)
            accepted = False
        if not accepted:
            self.engine.set_error("连接失败")
            return False
        return True

    def close(self):
        self.ready = False
        self.scanning = False
        self.closed = True
        self._poll_stop = True
        if _ble is not None:
            _ble.unbind(self)
        if not _bridge_loaded():
            return
        try:
            _bridge("stopScan")
        except Exception as error:
            _log("stopScan", error)
        try:
            _bridge("close")
        except Exception as error:
            _log("bridge close", error)

    # ---------------- 写入
    def write(self, data):
        if not self.ready:
            return False
        try:
            return bool(_bridge("writeHex", bytes(data).hex()))
        except Exception as error:
            _log("bridge write", error)
            return False


def _release_stale_link():
    """reload 后清掉上一份模块留下的 GATT/扫描，避免新连接撞 133。

    早期 reload 会丢掉旧 Class 句柄，旧 GATT 一直占着设备，只能手动关开蓝牙
    才能恢复。Class 句柄迁到持久模块后，这里在模块重新导入时先 stopScan+close，
    新连接就能直接成功。失败只记日志，不影响后续流程。
    """
    if not _bridge_loaded():
        return
    try:
        _bridge("stopScan")
    except Exception as error:
        _log("release stale stopScan", error)
    try:
        _bridge("close")
    except Exception as error:
        _log("release stale close", error)


try:
    _release_stale_link()
except Exception as error:
    _log("release stale", error)


def _shutdown_instance():
    """热更新前收尾上一份实例：停引擎线程、断 GATT、清掉 UI 回调。

    早期 reload 只丢模块对象，旧 Engine 线程和 GATT 回调仍在跑：主线程 Handler
    里的旧 Runnable 会在新模块导入后触发 Chaquopy 的 PyProxy 转换异常把主线程
    直接打崩（logcat: NotImplementedError _chaquopyGetDict is abstract），同时
    没人关闭的链路留在设备侧，只能手动关开蓝牙才能恢复。这里把旧实例彻底收尾。
    任何失败只记日志，不影响主流程。
    """
    engine = globals().get("_ENGINE")
    if engine is None:
        return
    try:
        engine.ui = None
    except Exception:
        pass
    try:
        engine.stop()
    except Exception as error:
        _log("shutdown engine", error)
    try:
        link = getattr(engine, "ble", None)
        if link is not None:
            link.close()
    except Exception as error:
        _log("shutdown ble", error)


def _register_shutdown():
    """把本实例的收尾函数存进持久模块，下一次 reload 先收尾旧实例再初始化。"""
    if _ble is None:
        return
    previous = getattr(_ble, "PREV_SHUTDOWN", None)
    if previous is not None:
        try:
            previous()
        except Exception as error:
            _log("shutdown previous", error)
    _ble.PREV_SHUTDOWN = _shutdown_instance


try:
    _register_shutdown()
except Exception as error:
    _log("register shutdown", error)


def _longest_manufacturer(raw, company_id):
    """从原始 AD 数据里取指定厂商的最长负载（与 APK 的解析等价）。"""
    if not raw:
        return None
    longest = None
    position = 0
    size = len(raw)
    while position + 1 < size:
        length = raw[position]
        if length == 0 or position + length >= size:
            break
        if raw[position + 1] == 0xFF and length >= 3 and position + 4 <= size:
            ident = raw[position + 2] | (raw[position + 3] << 8)
            if ident == company_id:
                end = min(position + 1 + length, size)
                payload = raw[position + 4:end]
                if longest is None or len(payload) > len(longest):
                    longest = payload
        position += length + 1
    return longest


def _build_advertis_data(payload, address):
    """0xAC + SN8 + MAC6，MAC 优先取负载尾部，否则用 Android 扫描地址补齐。"""
    if not payload or len(payload) < 9 or payload[0] != 0x01:
        return None
    result = bytearray(15)
    result[0] = 0xAC
    result[1:9] = payload[1:9]
    if len(payload) >= 25:
        for index in range(6):
            result[9 + index] = payload[24 - index]
        return bytes(result)
    mac = _parse_mac(address)
    if mac is None:
        return None
    result[9:15] = mac
    return bytes(result)


def _parse_mac(address):
    parts = str(address or "").split(":")
    if len(parts) != 6 or any(len(item) != 2 for item in parts):
        return None
    try:
        return bytes(int(item, 16) for item in parts)
    except ValueError:
        return None


