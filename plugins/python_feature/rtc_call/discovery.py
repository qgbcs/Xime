# @pkg 模块：局域网发现（UDP 广播探活，自动拿到名字/ IP /通话端口）
from .base import _log, _trace  # @pkg
# @pkg 分隔线（组装时整行剔除）
import json
import socket
import threading
import time

DISCOVERY_PORT = 50007
BROADCAST_EVERY = 2.0
PEER_TTL = 8.0


class _Discovery(object):
    """同一 Wi-Fi 下彼此可见：广播 probe，收到就回 hello。

    不开任何主机入站白名单，纯 UDP 自收自发；失败只降级（仍可手填 IP 呼叫）。
    """

    def __init__(self, name="xime"):
        self.name = str(name or "xime")[:24]
        self.port = 0          # 通话端口（RtcNet 绑定后回填）
        self.self_ip = ""
        self.self_ips = set()
        self.peers = {}        # ip -> {name, ip, port, ts}
        self.lock = threading.RLock()
        self.sock = None
        self.rx = None
        self.running = False
        self.error = ""

    # ---------------------------------------------------------------- 生命周期

    def start(self):
        if self.sock is not None:
            return True
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            except Exception:
                pass
            s.bind(("", DISCOVERY_PORT))
            s.settimeout(0.5)
            self.sock = s
        except Exception as error:
            self.error = "%s: %s" % (type(error).__name__, error)
            _log("discovery start", error)
            return False
        self.running = True
        t = threading.Thread(target=self._rx_loop, name="rtc-disc")
        t.setDaemon(True)
        self.rx = t
        t.start()
        t2 = threading.Thread(target=self._tx_loop, name="rtc-disc-tx")
        t2.setDaemon(True)
        t2.start()
        return True

    def stop(self):
        self.running = False
        s = self.sock
        self.sock = None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def snapshot(self):
        now = time.time()
        out = []
        with self.lock:
            for ip, item in list(self.peers.items()):
                if now - item.get("ts", 0) > PEER_TTL:
                    self.peers.pop(ip, None)
                    continue
                if ip == self.self_ip or ip in self.self_ips:
                    continue
                out.append(dict(item))
        out.sort(key=lambda x: (-x.get("ts", 0), x.get("name", "")))
        return out

    # ---------------------------------------------------------------- 收发

    def _tx_loop(self):
        while self.running:
            try:
                self._probe()
            except Exception as error:
                _log("probe", error)
            for _ in range(int(BROADCAST_EVERY / 0.2)):
                if not self.running:
                    return
                time.sleep(0.2)

    def _probe(self):
        s = self.sock
        if s is None or not self.port:
            return
        body = json.dumps({"t": "probe", "name": self.name, "port": int(self.port)},
                          ensure_ascii=False).encode("utf-8")
        for target in ("255.255.255.255", self._subnet_broadcast()):
            if not target:
                continue
            try:
                s.sendto(body, (target, DISCOVERY_PORT))
            except Exception as error:
                _log("probe send %s" % target, error)

    def _subnet_broadcast(self):
        ip = self.self_ip
        if not ip or ip.count(".") != 3:
            return ""
        return ip.rsplit(".", 1)[0] + ".255"

    def _rx_loop(self):
        while self.running:
            s = self.sock
            if s is None:
                return
            try:
                data, addr = s.recvfrom(2048)
            except socket.timeout:
                continue
            except Exception as error:
                if self.running:
                    self.error = "%s: %s" % (type(error).__name__, error)
                return
            try:
                msg = json.loads(data.decode("utf-8", "replace"))
            except Exception:
                continue
            ip = addr[0]
            if not isinstance(msg, dict):
                continue
            kind = msg.get("t")
            if kind == "probe":
                self._remember(ip, msg)
                self._reply(ip, addr[1])
            elif kind == "hello":
                self._remember(ip, msg)

    def _reply(self, ip, port):
        s = self.sock
        if s is None or not self.port:
            return
        body = json.dumps({"t": "hello", "name": self.name, "port": int(self.port)},
                          ensure_ascii=False).encode("utf-8")
        try:
            s.sendto(body, (ip, port))
        except Exception as error:
            _log("hello %s" % ip, error)

    def _remember(self, ip, msg):
        if ip == self.self_ip or ip in self.self_ips:
            return
        name = str(msg.get("name") or ip)[:24]
        port = int(msg.get("port") or 0)
        if port <= 0:
            return
        with self.lock:
            old = self.peers.get(ip) or {}
            self.peers[ip] = {"name": name, "ip": ip, "port": port, "ts": time.time(),
                              "new": False}
            if not old:
                _trace("发现对端 %s (%s:%d)" % (name, ip, port))
