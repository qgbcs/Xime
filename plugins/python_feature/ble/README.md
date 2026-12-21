# BLE 点对点消息链路（ble-peer）

两台 Android 手机在同一房间内通过 BLE 互发消息，**不影响手机上已有的 BLE 连接**
（例如 OPPO 与美的空调之间的 GATT 链路）。

实现方式：纯热加载 dex，不改 APK。Java 桥负责 BLE 回调，Python 模块负责
`DexClassLoader` 加载、事件轮询和对外 API。

- 适用设备：Android 5.0+（minSdk 24），实测 Android 8.1 / Android 15
- 模块版本标识：`ble-peer/3 chunk=244 pace=5`
- 实测日期：2026-12-15

---

## 1. 拓扑与角色

```
美的空调 ←—GATT client— OPPO（已有链路，保持不动）
                          │
                          │  新增第 2 条 GATT client
                          ▼
                     Nexus 6P（Advertiser + GATT Server）
```

角色分配原则：

- **Nexus 6P 做 peripheral**：广播自定义 Service，并开启 GATT Server。
- **OPPO 做 central**：扫描并连接 Nexus，只是多一条 `BluetoothGatt` 连接。

这样 OPPO 不需要同时做 peripheral，避免双角色；也不需要停掉或重建空调的
`BluetoothGatt`。模块内**不会**调用：

- `BluetoothAdapter.disable()/enable()`
- 其他 GATT 实例的 `disconnect()/close()`
- 全局扫描停止（只停自己的 `ScanCallback`）

因此空调链路与 BLE 链路可以并存。实测 OPPO 上
`BluetoothManager.getConnectedDevices(GATT)` 返回 2 条连接（空调 + Nexus）。

---

## 2. 文件清单

```
ble/
├── feature_ble.py                     # Python 侧 API + 内嵌 base64 dex
├── build_dex.py                       # ecj 编译 + d8 打包 + 回写 base64
├── rpc_demo.py                        # 通过 MQTT RPC 部署/操作（设备信息只走参数）
├── README.md                          # 本文档
└── java/com/qgb/ble/BlePeerBridge.java  # Java BLE 桥
```

`feature_ble.py` 不依赖 APK 内的 Kotlin 代码，只要手机上的 Python 进程能
`import` 它，就能加载 dex 并工作。

---

## 3. GATT 协议

### 3.1 UUID

| 用途 | UUID |
| --- | --- |
| Service | `6d713a10-2b7e-4f1a-9f0d-6c1f2a3b4c5d` |
| RX（client → server） | `6d713a11-2b7e-4f1a-9f0d-6c1f2a3b4c5d` |
| TX（server → client） | `6d713a12-2b7e-4f1a-9f0d-6c1f2a3b4c5d` |
| CCCD | `00002902-0000-1000-8000-00805f9b34fb` |

- RX：`PROPERTY_WRITE | PROPERTY_WRITE_NO_RESPONSE`，`PERMISSION_WRITE`
- TX：`PROPERTY_NOTIFY`，`PERMISSION_READ`，带 CCCD 描述符
- 广播数据只放 Service UUID（31 字节限制内），不放设备名

### 3.2 分帧

每条消息 = 4 字节大端长度 + payload：

```
+--------+--------+--------+--------+------------------+
| len>>24| len>>16| len>>8 | len    | payload (len)    |
+--------+--------+--------+--------+------------------+
```

- 单条消息上限 256KB（`MAX_FRAME = 262144`）
- 接收端按字节流重组，一次 GATT 写入/通知可能只包含半帧或多帧
- 连接断开时清空发送队列，避免旧消息在重连后误发

### 3.3 MTU、分片与流控

- client 连接后 `requestMtu(247)`；部分系统（实测 OPPO Android 15）会自动
  协商到 517
- 发送端分片大小 = `min(244, max(20, mtu - 3))`，**不跟随 517 放大**
- 每片发送后等回调（client 等 `onCharacteristicWrite`，server 等
  `onNotificationSent`），再延迟 5ms 发下一片
- 早期版本按 517-3=514 字节连续发送，Nexus 6P 在传 20KB 时会断链；
  固定 244 字节 + 5ms 后稳定

### 3.4 状态机

`role`：`idle` / `server` / `client`

`state`：

```
idle → starting → advertising        (server)
idle → scanning → connecting → connected → ready   (client)
任意状态 → disconnected / error
```

- server 断开后 500ms 重新广播
- client 断开后不自动重连；需要重新调用 `start_client()`
- `ready` 表示服务发现完成且 CCCD 已订阅

### 3.5 事件

Python 侧通过 `poll()` 取事件，不再需要 JVM → Python 回调：

```json
{"t":"state","role":"client","state":"ready","mtu":517,"subscribed":true}
{"t":"peer","addr":"XX:...","name":"..."}
{"t":"mtu","mtu":517}
{"t":"msg","side":"client","len":5,"hex":"68656c6c6f"}
{"t":"disconnected","status":0,"new_state":0}
{"t":"error","msg":"..."}
```

---

## 4. Python API

```python
import feature_ble as b

b.version()                    # "ble-peer/3 chunk=244 pace=5"
b.caps()                       # SDK/适配器/权限探测，不改状态

b.start_server()               # 广播 + GATT Server
b.start_client(15000)          # 扫描 15 秒并连接第一个匹配 Service 的对端

b.send("hello")                # UTF-8 文本
b.send_bytes(b"\x01\x02")      # 任意二进制
b.recv_text(5)                 # 等文本，超时返回 None
b.recv(5)                      # 等 bytes，超时返回 None

b.status()                     # role/state/mtu/subscribed/peer/queue/error
b.poll()                       # 取事件列表
b.events()                     # 取 recv() 期间缓存的非消息事件
b.stop()                       # 停广播/断开/清队列
```

要点：

- `send()` 只负责入队；`ready` 之前入队的消息会在就绪后发出
- `recv()` 会消费事件队列，把非 `msg` 事件放进 `_BACKLOG`
- 同一进程只支持一个实例（server 或 client 二选一）

---

## 5. 构建 dex

`feature_ble.py` 里内嵌了 `ble_peer.dex` 的 base64。修改 Java 后必须重新生成：

```bash
python build_dex.py \
  --ecj /path/to/ecj.jar \
  --r8 /path/to/r8.jar \
  --android-jar /path/to/android.jar
```

依赖：

| 文件 | 说明 |
| --- | --- |
| `ecj.jar` | Eclipse Java 编译器，3.47.0 实测可用 |
| `r8.jar` | 含 D8，8.7.18 实测可用 |
| `android.jar` | Android SDK `platforms/android-35/android.jar` |

`build_dex.py` 会：

1. `ecj -source 1.8 -target 1.8 -bootclasspath android.jar` 编译 Java
2. `d8 --min-api 24 --lib android.jar` 生成 `classes.dex`
3. base64 后写回 `feature_ble.py` 的 `DEX_B64_BEGIN/END` 标记之间

只改 Python 逻辑时不需要重新构建 dex。

---

## 6. 部署与热加载

目标路径（以 `com.qgb.xime` 为例）：

```
/data/user/0/com.qgb.xime/files/site-packages/feature_ble.py
```

部署顺序：

1. `import feature_ble as old; old.stop()` 停掉旧实例
2. 覆盖写入新的 `feature_ble.py`
3. `sys.modules.pop("feature_ble")`
4. `importlib.invalidate_caches()` 后重新 `import`

原因：

- 每次 `import` 都会创建新的 `DexClassLoader`，静态状态是**按 classloader 隔离**的；
  不停旧实例会留下仍在广播/连接的孤儿对象
- Android 14+ 不允许加载可写 dex，`_dex_path()` 会把 `ble_peer.dex` chmod 444；
  更新 dex 时先 chmod 644 再覆盖

`rpc_demo.py` 已把这套流程封装好：

```bash
# 在 multi_mqtt 仓库根目录运行
python rpc_demo.py deploy --topic <request-topic> --key <priv-key>
python rpc_demo.py server --topic <topic> --key <key>
python rpc_demo.py client --topic <topic> --key <key> --scan-ms 15000
python rpc_demo.py send   --topic <topic> --key <key> --text hello
python rpc_demo.py recv   --topic <topic> --key <key> --timeout 5
python rpc_demo.py status --topic <topic> --key <key>
python rpc_demo.py stop   --topic <topic> --key <key>
```

设备 topic / 私钥只从命令行传入，仓库里不保存任何真实值。

---

## 7. 真机实测（2026-12-15）

设备：

- OPPO K12x 5G，Android 15（SDK 35），已连接美的空调 1 条 GATT
- Nexus 6P，Android 8.1（SDK 27），无 GATT 连接

结果：

| 项目 | 结果 |
| --- | --- |
| 双向文本 | `hello-from-oppo` / `hello-from-nexus` 均正确收到 |
| 双向 20KB 二进制 | 两端 MD5 一致 |
| OPPO→Nexus 20KB 耗时 | 7.6s（244B 分片 + 5ms 间隔） |
| Nexus→OPPO 20KB 耗时 | 1.1s |
| 协商 MTU | 517（发送端仍按 244 分片） |
| 并存验证 | OPPO `getConnectedDevices(GATT)` 返回 2 条：空调 + Nexus |

---

## 8. 已知限制与注意事项

### 8.1 后台进程会被系统杀掉（最重要）

实测在 OPPO 后台跑完 20KB 传输后，应用进程被系统重启两次（应用日志
`files/logs/kime_*.log` 有两次启动记录，没有 Java 崩溃栈；同一时间 Nexus
进程一直存活）。进程里的空调插件和 BLE 模块一起消失，所以空调链路也断了。

- 这不是模块主动断开，模块没有任何关闭适配器/断开他人连接的代码
- ColorOS 等系统会清理后台应用；空调插件与 BLE 模块同进程，会一起受影响
- 需要长期稳定时：
  - 让讯飞输入法保持前台，或加入电池优化白名单
  - 或在 APK 内增加 `connectedDevice` 类型的前台服务（需要改 APK）

### 8.2 后台扫描限制

- Android 8.1：后台扫描有 30 秒窗口限制
- Android 12+：后台扫描依赖前台服务/位置权限策略
- 建议在应用可见时启动 client，或保证前台服务存活

### 8.3 吞吐

BLE 适合消息和小命令，不适合 pty/终端大流量。实测约 2.6KB/s
（OPPO→Nexus）到 17KB/s（Nexus→OPPO），可通过增大 `MAX_CHUNK`、降低
`PACE_MS` 调整，但稳定性会下降。

### 8.4 地址与配对

- 按 Service UUID 扫描，不绑定 MAC（Android 会轮换随机地址）
- 默认不配对、不加密；有敏感数据时请在应用层加 HMAC/AES-GCM
- 同一进程只允许一个 peer

### 8.5 API 兼容

- 代码按 API 35 编译，使用兼容旧版的 `BluetoothGatt` 重载（已废弃但可用）
- Nexus 6P（API 27）实测正常
- 需要 `BLUETOOTH_SCAN/CONNECT/ADVERTISE`（API 31+）或旧版蓝牙/定位权限

---

## 9. 排障

1. `version()` 不是 `ble-peer/3`：手机上加载的是旧 dex，重新部署并确认
   `sys.modules.pop` + 重新 import
2. `caps()["missing"]` 非空：运行时权限未授予
3. `state=scanning` 超时：检查对端是否在广播、手机是否在前台、定位服务是否开启
4. `send()` 返回 True 但对端收不到：看 `status()` 的 `subscribed` 是否为 true，
   以及 `state` 是否 `ready`
5. 频繁 `disconnected`：降低 `MAX_CHUNK`、增大 `PACE_MS`，并确认两端没有同时
   进行大流量扫描
6. 部署后出现两个广播/连接：旧实例没停，先 `stop()` 再覆盖文件

---

## 10. 安全

- 本目录不包含任何真实 MQTT topic、私钥、broker 凭据
- 部署与测试脚本通过命令行参数接收设备信息
- 不要把手机上的 `feature_ble.py` 或包含 topic 的日志提交到仓库

---

## 11. 附录：远程文件传输

当 MQTT RPC 不适合传大文件时，可以用现有 HTTP RPC 口直接 POST 文件：

```text
POST https://<rpc-host>/-r=open('<目标路径>','wb').write(q.rfile.read())
Body: 文件原始字节
```

服务端会把 `r=...` 当成 Python 代码执行，`q.rfile.read()` 是请求体。
同目录/子目录需要先通过 shell 创建；返回值是写入字节数。

本次交付即通过该方式把 `feature_ble.py`（约 42KB）、Java 源码和本文档
写入远端 `plugins/python_feature/ble/`。

---

## 12. 纯 Python 收发测试界面（手机端 UI）

`feature_ble.py` 内实现 `build_view(context)`，只用 Chaquopy 的原生 View
（LinearLayout / TextView / EditText / ScrollView），不依赖 APK 内的 Kotlin
布局，也不需要改 APK。界面标识 `UI_TAG = "ble-ui/1"`。

### 12.1 打开方式

菜单栏动态项（`ime.menu.items`，由 `RpcUiController.uiSet` 下发）里
`module` 指向 Python 模块名。蓝牙页要写 **feature_ble**，不要写
feature_filebrowser（那是文件浏览器）：

```python
print("MENU", jclass("com.kingzcheung.xime.util.RpcUiController").uiSet(
    "ime.menu.items", "json",
    json.dumps([{"label": "蓝牙收发", "icon": "",
                 "module": "feature_ble", "order": -1}],
               ensure_ascii=False)))
```

`order = -1` 排在剪贴板（0）之前，即菜单第一项。`FeedbackActivity` 会
`getModule("feature_ble").callAttr("build_view", this)`。

### 12.2 页面内容

| 卡片 | 内容 |
| --- | --- |
| 本机蓝牙能力 | SDK、适配器开关、本机名、多广播支持、广播端/扫描端可用性、缺失权限 |
| 链路角色 | 「本机当服务端」「本机当客户端」「停止 / 复位」「重新探测」 |
| 连接细节 | 角色、状态、MTU、单包字节数、订阅通知、发送队列、事件积压、桥版本、最近错误 |
| 对端 / 本机已有连接 | 对端名、地址、系统别名、类型（BLE/双模）、绑定状态；本机当前 GATT 连接列表（含空调链路） |
| 发送 | 文本、HEX（忽略空格）、ping / 1 KB / 20 KB 压测 |
| 收发统计 | 收发条数与字节数、最近发送/接收时间、最近一条消息预览 |
| 协议参数 | Service/RX/TX UUID、分帧与分片规则 |
| 事件日志 | 每条事件带毫秒时间戳，最多保留 400 行，可清空 |

实现要点：

- `build_view` 在主线程只建 View；BLE 启停与 `poll()`/`status()` 轮询在
  后台线程，刷新经 `Handler.post` 回主线程
- 状态每 250ms 刷新；`caps()` 每 5s、对端详情每 2s、本机 GATT 连接每 3s
- 页面关闭只停 UI 轮询，**BLE 链路继续运行**；要结束请点「停止 / 复位」
- 所有异常只写 `xime-ble` 日志并在页面日志里留一行，不影响收发主流程

### 12.3 权限

- Android 12+（SDK 31+）：`BLUETOOTH_SCAN` / `BLUETOOTH_CONNECT` /
  `BLUETOOTH_ADVERTISE` 三个一起申请（Java 桥对任意角色都校验这三个）
- Android 6–11：客户端扫描需要 `ACCESS_FINE_LOCATION`
- 授权回调 `on_activity_result` 会自动继续刚才点的角色

### 12.4 部署到两台手机

```bash
# 两台手机各执行一次（先部署模块）
python rpc_demo.py deploy --topic <手机A-topic> --key <key>
python rpc_demo.py deploy --topic <手机B-topic> --key <key>

# 角色：A 做服务端（广播），B 做客户端（扫描）
python rpc_demo.py server --topic <手机A-topic> --key <key>
python rpc_demo.py client --topic <手机B-topic> --key <key> --scan-ms 15000
```

部署只覆盖 `feature_ble.py`，dex 未变化时不会重复落盘（MD5 相同直接复用），
所以不需要重新构建 dex。

### 12.5 界面功能的 RPC 等价入口

页面上每个按钮都有同名 RPC，返回 JSON 字符串；页面没打开时也能启停与发送，
只是统计/日志只体现在返回值里（页面打开时会同步累加）。实现见
`feature_ble.py` 末尾「RPC 入口」段。

| RPC | 等价界面操作 | 说明 |
| --- | --- | --- |
| `ui_open()` | 菜单「蓝牙收发」 | 投递到主线程打开 `FeedbackActivity`，返回 `async` |
| `ui_close()` | 返回键退出 | 只关页面，链路保持 |
| `ui_state()` | — | `open/caps/status/host/peer/counts/last/logs/build` 全量快照 |
| `ui_role("server")` | 本机当服务端 | `ui_role("client")` / `"stop"` / `"refresh"` 同理 |
| `ui_send_text("hi")` | 文本框 + 发送文本 | 页面打开时计入 TX 统计与日志 |
| `ui_send_hex("00 01 ff")` | HEX 框 + 发送 HEX | 忽略空格、冒号、逗号、连字符 |
| `ui_send_bulk(20480)` | ping / 1 KB / 20 KB | 发送 N 个 `0x42` |
| `ui_clear_logs()` | 日志「清空」 | |

底层 API（`version/caps/start_server/start_client/send/send_bytes/recv/recv_text/
status/poll/events/stop`）同样可直接 RPC 调用；`rpc_demo.py` 里的
`ui-open/ui-close/ui-state/ui-role/ui-send/ui-hex/ui-bulk/ui-clear` 动作就是
这些入口的现成封装，例如：

```bash
python rpc_demo.py ui-state --topic <topic> --key <key>
python rpc_demo.py ui-role  --topic <topic> --key <key> --role server
python rpc_demo.py ui-send  --topic <topic> --key <key> --text "RPC-测试"
```

系统限制（与界面无关，属 Android 行为）：

- **Android 12+ 后台扫描**：应用在后台时 `ui_role("client")` 能返回成功，但扫描
  拿不到结果（实测 OPPO/Android 15 会 15s 超时）。需要先在手机上打开页面或让
  输入法在前台，再启动客户端。
- **后台启动页面**：Android 10+ 会拦截后台 `startActivity`，`ui_open()` 在
  OPPO/Android 15 上可能返回成功但页面不出现；Nexus 6P/8.1 实测可以远程打开。
  菜单点击不受此限制。
- 进程被系统回收后，模块状态（角色、统计、日志）会归零；先 `ui-role server`
  重建服务端即可。

---

## 13. BLE RPC 服务端（`ble_rpc.py`）

复用 `feature_ble` 的 GATT Server / 4 字节大端分帧，在手机侧执行 ESP32-C3 发来的
Python RPC 请求。模块名与 ESP32 侧一致为 `ble_rpc.py`，默认使用 unified 协议，
双方共用 128-bit UUID `6d713a20-...` / `6d713a21-...` / `6d713a22-...`、
4 字节大端分帧和 UTF-8 JSON envelope。默认使用独立 `PythonExecutor`（不阻塞
MQTT/HTTP 主 RPC），接口与 ESP32 服务端对齐为 `serve()/stop()/status()`。

```python
import ble_rpc as br
print(br.serve())         # 开启 GATT Server + 广播 + 后台轮询线程
print(br.status())
print(br.stop())
```

`start()` 保留为 `serve()` 的兼容别名。部署时直接覆盖到
`/data/user/0/com.qgb.xime/files/site-packages/ble_rpc.py`，
`sys.modules.pop` + `importlib.invalidate_caches()` 后重新 import 即可，无需重编 APK。
默认无配对/无认证，正式对外使用前必须增加启用开关与 token/HMAC 校验。


