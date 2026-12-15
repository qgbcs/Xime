#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通过 MQTT RPC 部署/操作 feature_ble。

设备信息（request topic / 私钥）只从命令行传入，本文件不保存任何真实值。
默认在 multi_mqtt 仓库根目录运行；也可用 --client-dir 指定 client 所在目录。

    python rpc_demo.py deploy --topic <topic> --key <key>
    python rpc_demo.py server --topic <topic> --key <key>
    python rpc_demo.py client --topic <topic> --key <key> --scan-ms 15000
    python rpc_demo.py send   --topic <topic> --key <key> --text hello
    python rpc_demo.py recv   --topic <topic> --key <key> --timeout 5
    python rpc_demo.py status --topic <topic> --key <key>
    python rpc_demo.py stop   --topic <topic> --key <key>
    python rpc_demo.py menu   --topic <topic> --key <key>   # 菜单第一项「蓝牙收发」

界面功能的 RPC 等价入口（与页面按钮一一对应）：
    python rpc_demo.py ui-open  --topic <topic> --key <key>   # 打开页面
    python rpc_demo.py ui-close --topic <topic> --key <key>   # 关页面（链路保持）
    python rpc_demo.py ui-state --topic <topic> --key <key>   # 全部状态/统计/日志
    python rpc_demo.py ui-role  --topic <topic> --key <key> --role server
    python rpc_demo.py ui-send  --topic <topic> --key <key> --text 你好
    python rpc_demo.py ui-hex   --topic <topic> --key <key> --hex "00 01 ff"
    python rpc_demo.py ui-bulk  --topic <topic> --key <key> --size 20480
    python rpc_demo.py ui-clear --topic <topic> --key <key>
"""
import argparse
import base64
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REMOTE_MODULE = "/data/user/0/com.qgb.xime/files/site-packages/feature_ble.py"


def build_deploy(module_path):
    with open(module_path, "rb") as handle:
        payload = base64.b64encode(handle.read()).decode()
    return (
        "import base64, importlib, sys\n"
        "try:\n"
        "    import feature_ble as old\n"
        "    old.stop()\n"
        "except Exception:\n"
        "    pass\n"
        "open(%r, 'wb').write(base64.b64decode(%r))\n"
        "sys.modules.pop('feature_ble', None)\n"
        "importlib.invalidate_caches()\n"
        "import feature_ble as b\n"
        "print('VERSION', b.version())\n"
        "print('STATUS', b.status())\n"
    ) % (REMOTE_MODULE, payload)


def build_code(args):
    if args.action == "deploy":
        return build_deploy(args.module)
    if args.action == "server":
        return (
            "import time, feature_ble as b\n"
            "print('START', b.start_server())\n"
            "time.sleep(1.5)\n"
            "print('STATUS', b.status())\n"
            "print('EVENTS', b.poll())\n"
        )
    if args.action == "client":
        return (
            "import time, feature_ble as b\n"
            "print('START', b.start_client(%d))\n"
            "time.sleep(4)\n"
            "print('STATUS', b.status())\n"
            "print('EVENTS', b.poll())\n" % args.scan_ms
        )
    if args.action == "send":
        return (
            "import feature_ble as b\n"
            "print('SEND', b.send(%r))\n" % args.text
        )
    if args.action == "send_hex":
        return (
            "import feature_ble as b\n"
            "print('SEND', b.send_bytes(bytes.fromhex(%r)))\n" % args.hex
        )
    if args.action == "recv":
        return (
            "import feature_ble as b\n"
            "print('RECV', b.recv_text(%r))\n" % args.timeout
        )
    if args.action == "status":
        return (
            "import feature_ble as b\n"
            "print('STATUS', b.status())\n"
            "print('EVENTS', b.poll())\n"
        )
    if args.action == "caps":
        return (
            "import feature_ble as b\n"
            "print('CAPS', b.caps())\n"
        )
    if args.action == "page":
        return (
            "import time\n"
            "import feature_ble as b\n"
            "from java import jclass\n"
            "ctx = b._app()\n"
            "jclass('com.kingzcheung.xime.ui.feedback.FeedbackActivity')"
            ".Companion.start(ctx, 'feature_ble')\n"
            "time.sleep(2.0)\n"
            "page = b._UI.get('page')\n"
            "print('PAGE', page is not None, 'closed=', None if page is None else page.closed)\n"
            "print('LOGS', [] if page is None else page.logs[-6:])\n"
            "print('STATUS', b.status())\n"
        )
    if args.action == "logs":
        return (
            "import feature_ble as b\n"
            "page = b._UI.get('page')\n"
            "if page is None:\n"
            "    print('PAGE', None)\n"
            "else:\n"
            "    print('COUNTS', page.tx_msgs, page.tx_bytes, page.rx_msgs, page.rx_bytes)\n"
            "    print('LOGS', page.logs[-10:])\n"
            "print('STATUS', b.status())\n"
        )
    if args.action == "host":
        return (
            "import feature_ble as b\n"
            "print('HOST', b._host_conns())\n"
        )
    if args.action == "stop":
        return (
            "import feature_ble as b\n"
            "try:\n"
            "    b.stop()\n"
            "except Exception:\n"
            "    pass\n"
            "print('STATUS', b.status())\n"
        )
    if args.action == "menu":
        return (
            "import json\n"
            "from java import jclass\n"
            "print('MENU', jclass('com.kingzcheung.xime.util.RpcUiController').uiSet(\n"
            "    'ime.menu.items', 'json',\n"
            "    json.dumps([{'label': '蓝牙收发', 'icon': '',\n"
            "                 'module': 'feature_ble', 'order': -1}],\n"
            "               ensure_ascii=False)))\n"
        )
    # ---- 界面功能的 RPC 等价入口（与页面按钮一一对应）
    if args.action == "ui-open":
        return (
            "import feature_ble as b\n"
            "print('UI', b.ui_open())\n"
        )
    if args.action == "ui-close":
        return (
            "import feature_ble as b\n"
            "print('UI', b.ui_close())\n"
        )
    if args.action == "ui-state":
        return (
            "import feature_ble as b\n"
            "print('UI', b.ui_state())\n"
        )
    if args.action == "ui-role":
        return (
            "import feature_ble as b\n"
            "print('UI', b.ui_role(%r))\n" % args.role
        )
    if args.action == "ui-send":
        return (
            "import feature_ble as b\n"
            "print('UI', b.ui_send_text(%r))\n" % args.text
        )
    if args.action == "ui-hex":
        return (
            "import feature_ble as b\n"
            "print('UI', b.ui_send_hex(%r))\n" % args.hex
        )
    if args.action == "ui-bulk":
        return (
            "import feature_ble as b\n"
            "print('UI', b.ui_send_bulk(%d))\n" % args.size
        )
    if args.action == "ui-clear":
        return (
            "import feature_ble as b\n"
            "print('UI', b.ui_clear_logs())\n"
        )
    raise SystemExit("未知 action: %s" % args.action)


def parse_key(text):
    allowed = set("0123456789+-*/()% .")
    if text and all(ch in allowed for ch in text):
        try:
            return eval(text, {"__builtins__": {}}, {})
        except Exception:
            pass
    return text


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=[
        "deploy", "server", "client", "send", "send_hex",
        "recv", "status", "caps", "page", "logs", "host", "stop", "menu",
        "ui-open", "ui-close", "ui-state", "ui-role",
        "ui-send", "ui-hex", "ui-bulk", "ui-clear",
    ])
    parser.add_argument("--topic", required=True, help="设备 request topic")
    parser.add_argument("--key", required=True, help="客户端私钥或数字表达式")
    parser.add_argument("--client-dir", default=os.getcwd(),
                        help="multi_mqtt 仓库目录（含 client/）")
    parser.add_argument("--module", default=os.path.join(HERE, "feature_ble.py"))
    parser.add_argument("--scan-ms", type=int, default=15000)
    parser.add_argument("--text", default="hello")
    parser.add_argument("--hex", default="00ff")
    parser.add_argument("--role", default="server", help="ui-role: server/client/stop/refresh")
    parser.add_argument("--size", type=int, default=1024, help="ui-bulk 字节数")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--rpc-timeout", type=float, default=40.0)
    parser.add_argument("--min-brokers", type=int, default=6)
    args = parser.parse_args()

    sys.path.insert(0, os.path.abspath(args.client_dir))
    from client import client_mqtt

    code = build_code(args)
    result = client_mqtt.rpc(
        code,
        t=args.topic,
        o=args.rpc_timeout,
        k=parse_key(args.key),
        mb=args.min_brokers,
    )
    shown = {key: result.get(key) for key in ("ok", "latency_ms", "stdout", "error")}
    print(json.dumps(shown, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
