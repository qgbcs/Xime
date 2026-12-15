"""美的 BLE 桥的持久状态：Java 桥 Class 句柄 + 事件轮询线程 + 接收者。

feature_midea 会被 app.reload_module 从 sys.modules 删除后重新 import，模块级
变量全部重建。早先把 DexClassLoader 载入的 Class 和轮询线程都放在 feature_midea
里，reload 后旧 Class 上的 GATT 连接与扫描回调再没有句柄：Android 端一直占着
设备，新连接直接 133、扫描被拒，只能手动关开蓝牙系统栈才能恢复。

把「Class 句柄 + 轮询线程 + 事件接收者」放进这个不会被 reload 的模块后：
reload 后新模块复用同一个 Class，连接前 close() 能真正关掉旧 GATT，扫描也能
正常 stopScan。

边缘约束：本模块任何异常都只降级（调用方 try/except），不阻塞 MQTT/HTTP 主流程。
"""

import threading
import time

# DexClassLoader 载入的 Class 与 loader：跨 reload 复用
BRIDGE = {}
# 当前 BleLink 实例（reload 后由新实例覆盖，避免旧实例和新实例同时消费事件）
SINK = None

_LOCK = threading.RLock()
_POLLER = None
_STOP = False


def bind(sink):
    """把当前 BleLink 设为事件接收者。"""
    global SINK
    SINK = sink


def unbind(sink):
    """只解除自己，避免误清掉 reload 后新绑定的实例。"""
    global SINK
    if SINK is sink:
        SINK = None


def ensure_poller():
    """启动唯一的事件轮询线程：只创建一次，reload 后继续复用。"""
    global _POLLER, _STOP
    with _LOCK:
        if _POLLER is not None and _POLLER.is_alive():
            return
        _STOP = False
        _POLLER = threading.Thread(target=_loop, name="midea-ble-poll", daemon=True)
        _POLLER.start()


def stop_poller():
    global _STOP
    _STOP = True


def _loop():
    while not _STOP:
        sink = SINK
        if sink is not None:
            try:
                sink.poll_tick()
            except Exception:
                time.sleep(0.3)
        time.sleep(0.05)
