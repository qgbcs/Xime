# @pkg 模块：自动连接配置持久化与扫描启动
from .base import _ACTIVE, _log, json, os, threading, time  # @pkg
from .ui import _ENGINE  # @pkg
# @pkg 分隔线（组装时整行剔除）
_AUTO_CONNECT = {"thread": None}
_AUTO_CONF = {"path": None, "value": None, "loaded": False}


def _config_path():
    """自动连接配置持久化位置：runtime_pip.FILES_DIR/midea_auto.json，取不到退回模块目录。"""
    path = _AUTO_CONF.get("path")
    if path:
        return path
    base = None
    try:
        import runtime_pip
        base = getattr(runtime_pip, "FILES_DIR", None)
    except Exception as error:
        _log("runtime_pip", error)
    if not base:
        base = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(str(base), "midea_auto.json")
    _AUTO_CONF["path"] = path
    return path


def _load_auto(force=False):
    """读取“下次打开自动连接”的设备；任何异常只返回 None，不影响主流程。"""
    if _AUTO_CONF["loaded"] and not force:
        return _AUTO_CONF["value"]
    value = None
    try:
        path = _config_path()
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                data = json.loads(handle.read() or "{}")
            address = str(data.get("address") or "").strip().upper()
            if address:
                value = {"address": address, "name": str(data.get("name") or "")}
    except Exception as error:
        _log("load auto", error)
    _AUTO_CONF["value"] = value
    _AUTO_CONF["loaded"] = True
    return value


def _save_auto(address, name=""):
    """保存/清除自动连接设备；address 为空表示清除，写盘失败只记日志。"""
    address = str(address or "").strip().upper()
    value = {"address": address, "name": str(name or "")} if address else None
    _AUTO_CONF["value"] = value
    _AUTO_CONF["loaded"] = True
    try:
        with open(_config_path(), "w", encoding="utf-8") as handle:
            handle.write(json.dumps(value or {}, ensure_ascii=False))
    except Exception as error:
        _log("save auto", error)
    return value


def _find_device(devices, address):
    address = str(address or "").upper()
    for item in devices or []:
        if str(item.get("address") or "").upper() == address and item.get("handshakable"):
            return item["address"]
    return None


def _auto_connect(context):
    """打开页面后按已保存配置自动扫描并连接；未配置或失败只记日志，不影响手动操作。"""
    auto = _load_auto()
    if not auto:
        _ENGINE.note("未设置自动连接设备（点设备右侧 ☆）")
        return None
    address = auto["address"]
    thread = _AUTO_CONNECT.get("thread")
    if thread is not None and thread.is_alive():
        return thread

    def worker():
        try:
            for attempt in range(3):
                if _ACTIVE.get("page") is None:
                    return
                found = None
                # 每轮重试先停掉上一轮（可能已被系统降频/退化）的扫描，再重新开始：
                # 实测长时间不停的扫描会越来越慢，空调广播会整段漏掉。
                try:
                    if _ENGINE.ble is not None:
                        _ENGINE.ble.stop_scan()
                except Exception as error:
                    _log("auto stop scan", error)
                time.sleep(0.6)
                deadline = time.time() + 20.0
                while time.time() < deadline:
                    snapshot = _ENGINE.snapshot()
                    if snapshot["connection"] != "idle":
                        return
                    found = _find_device(snapshot["devices"], address)
                    if found is not None:
                        break
                    if not snapshot["scanning"]:
                        if not _start_scan(context):
                            time.sleep(1.0)
                    time.sleep(0.3)
                if found is None:
                    _ENGINE.note("自动连接：没扫到 %s（第 %d 次）" % (address, attempt + 1))
                    continue
                _ENGINE.note("自动连接 %s" % found)
                _ENGINE.put(("connect", found))
                deadline = time.time() + 30.0
                while time.time() < deadline:
                    snapshot = _ENGINE.snapshot()
                    if snapshot["connection"] == "connected":
                        _ENGINE.note("空调已连接")
                        return
                    if _ACTIVE.get("page") is None:
                        return
                    time.sleep(0.3)
                _ENGINE.note("自动连接超时（第 %d 次）" % (attempt + 1))
            _ENGINE.note("自动连接未成功，可手动点连接")
        except Exception as error:
            _log("auto connect", error)

    thread = threading.Thread(target=worker, name="midea-auto", daemon=True)
    _AUTO_CONNECT["thread"] = thread
    thread.start()
    return thread


def _start_scan(context):
    if _ENGINE.snapshot()["connection"] != "idle":
        _ENGINE.note("已连接，扫描会打断当前连接；如需重新扫描请先点“断开”")
        return False
    if _ENGINE.ble is None:
        _ENGINE.attach(context, _refresh_page)
    ok = _ENGINE.ble.start_scan() if _ENGINE.ble is not None else False
    if not ok:
        _ENGINE.note("扫描未能启动，请检查蓝牙开关与权限")
    return ok


def _refresh_page():
    page = _ACTIVE.get("page")
    if page is not None:
        page.render()
