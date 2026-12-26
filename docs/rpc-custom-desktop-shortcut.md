# RPC 自定义桌面图标

本文记录 Xime 通过 RPC 创建桌面图标的两种方式，以及“报时”和“关屏”两个已落地示例。

- **pinned 快捷方式**：由 `ShortcutManager.requestPinShortcut` 动态创建，适合做“一键入口”。
- **应用图标 + App Shortcuts**：由 `activity-alias` 和 `res/xml/shortcuts_*.xml` 声明，长按应用图标显示自定义菜单。

> 关键限制：pinned 快捷方式的长按菜单由桌面（Launcher）控制，App 不能往里面加菜单项。需要“单击执行 + 长按菜单”时，请使用应用图标，而不是 pinned 快捷方式。

## 能力对照

| 功能 | 图标类型 | RPC / 配置 | 单击 | 长按 |
|---|---|---|---|---|
| 报时 | pinned 快捷方式 | `createShortcut("报时")` | Toast 当前时间 | 桌面默认菜单 |
| 关屏一键 | pinned 快捷方式 | `screen_off_create_shortcut()` | 关屏 | 桌面默认菜单 |
| 关屏应用图标 | 应用图标 | `ScreenOffAlias` + `shortcuts_screen_off.xml` | 关屏 | 自动获取 IP / 手动输入 IP |

pinned 图标右下角通常带一个小链接角标；应用图标没有。两者名称可能相同，注意区分。

## 前置条件

- Android 8.0（API 26）及以上。
- 调用 `requestPinShortcut` 时 App 必须在前台 Activity 或前台服务中，否则可能返回失败或抛：
  `Calling application must have a foreground activity or a foreground service`。
- `requested=true` 只表示系统已接受请求，不表示图标已经落桌；部分桌面会弹出“添加至桌面”，需要用户点“添加”。
- 目标 Activity 必须已在 `AndroidManifest.xml` 中声明；不能只靠 Python 动态注册 Activity。

## 通过 MQTT RPC 创建

使用项目现有的 `client_mqtt.rpc`，把 `<topic>` 换成目标设备的 request topic，`KEY` 换成该设备 RPC 私钥；不要把真实密钥写进仓库。

### 关屏一键图标

```python
from client import client_mqtt

KEY = ...  # 设备 RPC 私钥，不要提交到仓库
result = client_mqtt.rpc(
    'screen_off_create_shortcut()',
    t='<topic>', o=8, k=KEY, mb=6,
)
print(result)
```

返回示例：

```json
{"ok": true, "requested": true, "id": "xime_screen_off_...", "label": "关屏", "need_confirm": true}
```

### 自定义名称或图标

```python
result = client_mqtt.rpc(
    'screen_off_create_shortcut("关屏", "/data/user/0/com.qgb.xime/files/screen_off.png")',
    t='<topic>', o=8, k=KEY, mb=6,
)
print(result)
```

`icon` 必须是 App 可读的绝对路径；建议放在应用私有目录 `/data/user/0/com.qgb.xime/files/` 下。为空时使用内置矢量图标 `ic_screen_off.xml`。

### 报时图标

```python
result = client_mqtt.rpc(
    'createShortcut("报时")',
    t='<topic>', o=8, k=KEY, mb=6,
)
print(result)
```

也可以传自定义 PNG：

```python
client_mqtt.rpc(
    'createShortcut("报时", "/data/user/0/com.qgb.xime/files/shortcut_icon.png")',
    t='<topic>', o=8, k=KEY, mb=6,
)
```

### 开启无障碍图标（一键直接开启）

pinned 快捷方式指向 `ShortcutActionActivity`：`python_module=feature_shortcut`、`python_func=enable_accessibility_action`、`python_args={}`；点一下直接写 Secure 设置开启无障碍服务（需先 `adb shell pm grant com.qgb.xime android.permission.WRITE_SECURE_SETTINGS`，否则会 Toast 权限错误）。

```python
# 设备端 RPC 代码：钉一个走 ShortcutActionActivity 的 pinned 快捷方式
from com.chaquo.python import Python
from java import jclass
ctx = Python.getPlatform().getApplication()
intent = jclass("android.content.Intent")(ctx, jclass("com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity"))
intent.setAction("android.intent.action.VIEW")
intent.addFlags(0x10000000 | 0x00008000)
intent.putExtra("python_module", "feature_shortcut")
intent.putExtra("python_func", "enable_accessibility_action")
intent.putExtra("python_args", "{}")
si = (jclass("android.content.pm.ShortcutInfo$Builder")(ctx, "xime_accessibility")
      .setShortLabel("开启无障碍").setLongLabel("随手输入法 一键开启无障碍")
      .setIcon(jclass("android.graphics.drawable.Icon").createWithResource(ctx, int(ctx.getApplicationInfo().icon)))
      .setIntent(intent).build())
ctx.getSystemService("shortcut").requestPinShortcut(si, None)
```

## 通过 HTTP RPC 创建

设备的 `files/rpc.json` 中若 `http_enabled=true`，可以直接走 HTTP，不必经过 MQTT。端口、Basic Auth 以实际配置为准：

```python
import base64
import urllib.parse
import urllib.request

base = 'http://<device_ip>:<http_port>/'
auth = 'Basic ' + base64.b64encode(b'<user>:<password>').decode()
code = 'print(screen_off_create_shortcut())'

req = urllib.request.Request(
    base + urllib.parse.quote(code, safe=''),
    headers={'Authorization': auth},
)
print(urllib.request.urlopen(req, timeout=15).read().decode())
```

HTTP RPC 的代码放在 URL path 中，需要 URL 编码；`print(...)` 的输出就是响应体。

## RPC 实现位置

### Python 包装

`app/src/main/python/app.py`：

```python
def screen_off_create_shortcut(label="关屏", icon=None):
    try:
        if RpcUiController is None:
            raise RuntimeError("RpcUiController unavailable")
        return RpcUiController.createScreenOffShortcut(
            str(label or "关屏"), None if icon is None else str(icon))
    except Exception:
        return json.dumps({"ok": False, "error": traceback.format_exc(limit=3)},
                          ensure_ascii=False)
```

报时图标对应 `create_shortcut` / `createShortcut` 包装。

### Kotlin 核心

`app/src/main/java/com/kingzcheung/xime/util/RpcUiController.kt`：

```kotlin
val target = Intent(appContext, ShortcutActionActivity::class.java).apply {
    action = Intent.ACTION_VIEW
    addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
    putExtra(ShortcutActionActivity.EXTRA_MODULE, "feature_shortcut")
    putExtra(ShortcutActionActivity.EXTRA_FUNC, "run_screen_off_action")
    putExtra(ShortcutActionActivity.EXTRA_ARGS, "{}")
}
val icon = Icon.createWithResource(
    appContext.packageName,
    com.kingzcheung.xime.R.drawable.ic_screen_off
)
val shortcut = ShortcutInfo.Builder(
    appContext,
    "xime_screen_off_" + System.currentTimeMillis()
)
    .setShortLabel(title)
    .setLongLabel(title)
    .setIcon(icon)
    .setIntent(target)
    .build()
val requested = appContext.getSystemService(ShortcutManager::class.java)
    .requestPinShortcut(shortcut, null)
```

`createShortcut` 的结构相同，目标同样是 `ShortcutActionActivity`，动作换成
`feature_shortcut.show_time_action`，图标为空时用内置时钟图标。

旧版 `ScreenOffActivity` / `ShortcutToastActivity` / `MideaEntryActivity` 已删除；
应用启动时 `RpcUiController.migrateLegacyShortcuts()` 会把桌面上已有的旧 pinned
快捷方式原地迁移到两个通用宿主，保留原 id、标签和桌面位置。

## 应用图标 + 长按菜单

关屏长按菜单不使用 pinned 快捷方式，而是由应用图标提供：

- `AndroidManifest.xml` 声明 `activity-alias`：`.ui.shortcut.ScreenOffAlias`，`MAIN/LAUNCHER`，`targetActivity=.ui.shortcut.ShortcutActionActivity`；无 extra 时由别名组件名映射到 `feature_shortcut.run_screen_off_action`。
- alias 的 `meta-data` 指向 `@xml/shortcuts_screen_off`。
- `res/xml/shortcuts_screen_off.xml` 声明两个静态 Shortcut：
  - `screen_off_auto_ip` → 自动获取 IP
  - `screen_off_manual_ip` → 手动输入 IP

`MideaAlias` 直接指向 `FeedbackActivity`，`FeedbackActivity` 按别名组件名映射到
`feature_midea`；`TimeToastAlias` 指向 `ShortcutActionActivity`，映射到
`feature_shortcut.show_time_action`。

实机验证：

- 长按 **应用图标**（无链接角标）→ 出现“自动获取 IP / 手动输入 IP”。
- 长按 **pinned 图标**（带角标）→ 只有“应用详情 / 移除”，这是桌面行为，App 无法改写。

如果希望桌面图标同时支持“单击关屏 + 长按菜单”，请从应用抽屉把“关屏”应用图标拖到桌面；pinned 图标只适合纯一键入口。

## 关屏链路

1. 点击 `ScreenOffAlias` 或 pinned 关屏图标，进入通用动作宿主 `ShortcutActionActivity`。
2. 调用 `feature_shortcut.run_screen_off_action(appContext, "{}")`，内部执行 `run_screen_off`。
3. 从 `files/screen_off.json` 读取 IP；没有 IP 时打开 `ScreenOffConfigActivity`。
4. 后台线程 GET：
   `http://<x230_ip>:1122/r=Win.user32.SendMessageW(0xFFFF,0x0112,0xF170,2)`。
5. 结果写入 `RpcUiController.setState("screen_off.last_result", ...)`；Toast 仅做提示，失败不影响主流程。

关屏配置 RPC：

```python
print(screen_off_get_topic())          # 默认 x230
print(screen_off_set_topic("x230"))    # 空值恢复默认
print(screen_off_get_ip())
print(screen_off_set_ip("<x230_ip>"))
print(screen_off_auto_ip())            # 使用已保存 topic
print(screen_off_auto_ip("x230"))      # 临时指定 topic
print(screen_off_test())               # 请求 /r=1+1，期望 HTTP 200 + body 2
```

自动获取 IP 不新建 `client_mqtt`，直接复用 `server.mqtt_net`：

- 包装 `mqtt_net.message_callback`，在 reply topic 上只做 RPC 匹配，不转发给 `server.handle_message`。
- 使用 `mqtt_net.publish_broadcast(..., client_private_key_bytes=key)` 发送。
- 私钥从手机 `files/rpc.json` 的 `client_private_key` 读取；缺失时自动获取会失败，可用 `screen_off_set_key(...)` 补齐。
- 回包 `req_id` 可能是裸 base（不带 `|签名`），pending 必须按 base `req_id` 匹配。

## 常见问题

### requested=true 但桌面没有图标

- App 是否在前台？后台调用会被系统拒绝。
- 桌面是否弹了“添加至桌面”但没点“添加”？
- 用 `adb shell dumpsys shortcut | grep xime_screen_off` 看是否已经 `Pinned`。
- 检查桌面当前页；pinned 图标可能被放到最后一页。

### 长按没有“自动获取 IP / 手动输入 IP”

- 你长按的可能是 pinned 图标（右下角有小链接角标）；它只有桌面默认菜单。
- 请长按 **应用图标**（无角标）；应用抽屉里“关屏”图标长按已验证会出现两个菜单项。
- 如果桌面只有 pinned 图标，把应用图标从抽屉拖到桌面。

### 自动获取 IP 超时

- `files/rpc.json` 是否有 `client_private_key`？缺失会导致发不出去。
- 目标 topic 是否正确？设置页的 topic 默认 `x230`。
- 回包 `req_id` 是否为裸 base？是则 pending 要用 base 匹配。
- 手机和 x230 是否在同一局域网？x230 是否能访问用于探测本机 IP 的外网地址？

### 手动输入 IP 保存失败

- 中文输入法可能输入全角数字/点；`normalize_host` 会先转半角，再校验 IPv4。
- 只支持 IPv4；`http://` 前缀会被去掉。

### Toast 报错

- RPC 线程直接 Toast 会报 `Can't toast on a thread that has not called Looper.prepare()`；
  需要 `Handler(Looper.getMainLooper()).post(dynamic_proxy(Runnable))`。
- 动态代理类如果自定义 `__init__`，必须先调用 `super().__init__()`，否则会报
  `object's superclass __init__ must be called`。

### 重装 APK 后 Python 改动丢失

- 纯 Python 逻辑可以通过 `files/site-packages/feature_shortcut.py` 覆盖，并用
  `app.reload_module("feature_shortcut")` 热加载，不必编译 APK。
- 重装 APK 时，overlay 策略可能把旧的同名覆盖移走；以 APK 内置版本为准，必要时重新热更新。

## 调试命令

```bash
# 查看 pinned 快捷方式
adb shell dumpsys shortcut | grep xime_screen_off

# 查看当前界面和菜单
adb shell uiautomator dump /sdcard/ui.xml
adb pull /sdcard/ui.xml .

# 直接启动关屏设置页
adb shell am start -n com.qgb.xime/com.kingzcheung.xime.ui.shortcut.ScreenOffConfigActivity

# 查看应用 RPC 配置（注意包含密钥，不要外传）
adb shell run-as com.qgb.xime cat files/rpc.json

# 验证构建版本
# RPC: print(buildInfo())
```

## 安全与边界

- 不要在文档、提交信息或脚本中写入真实 RPC 私钥、broker 凭据、设备地址；示例统一用占位符。
- `multi_mqtt` 是上游库目录，业务逻辑放在 App 专属的 `feature_shortcut.py`、`app.py` 和 Kotlin 层；不要往 `multi_mqtt` 塞临时/专有代码。
- 快捷方式、Toast、统计等边缘功能失败只允许降级，不得影响 MQTT/HTTP RPC 主流程。
- pinned 快捷方式长按菜单归桌面所有，不要把它当成可自定义的 App 菜单。
