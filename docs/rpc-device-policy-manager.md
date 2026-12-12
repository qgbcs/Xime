# RPC：DeviceAdmin / DeviceOwner 设备管理（feature_admin）

本文是 xime 内置 DPM（`android.app.admin.DevicePolicyManager`）能力的完整说明与 **可复制的 RPC 调用代码**。

- Python 模块：`app/src/main/python/feature_admin.py`
- Kotlin 桥：`app/src/main/java/com/kingzcheung/xime/util/AdminBridge.kt`
- 管理组件：`app/src/main/java/com/kingzcheung/xime/admin/XimeAdminReceiver.kt`
- 策略声明：`app/src/main/res/xml/device_admin.xml`（`<uses-policies>` 故意留空）
- 清单声明：`app/src/main/AndroidManifest.xml` 中 `BIND_DEVICE_ADMIN` + `<receiver>`

> 铁律：本模块是边缘功能。未授权时所有写操作直接返回 `authorized=false`，不碰系统状态，
> 也不影响 APK 安装/升级/卸载。

---

## 1. 实测状态（Nexus 6P / Android 8.1 / SDK 27）

| 项目 | 实测结果 |
|---|---|
| 授权前 `status()` | `is_admin=false, is_device_owner=false, can_manage=false` |
| 授权前写操作 | `hide/suspend/disable/grant` 均返回 `authorized=false`，微信仍 `hidden=false`、`enabled=3` 未变 |
| `adb install -r`（DO 前后） | 均 `Success` |
| `adb uninstall`（DO 后） | `Failure [DELETE_FAILED_DEVICE_POLICY_MANAGER]` |
| `dpm set-device-owner` | `Success: Device owner set to package ComponentInfo{com.qgb.xime/com.kingzcheung.xime.admin.XimeAdminReceiver}` |
| DO 后 RPC | `is_device_owner=true`；`hide('com.tencent.mm')`→`hidden=true`，`unhide`→`hidden=false` |
| 静默权限 | `grant/deny/reset_permission` 状态 1/2/0 全部生效 |

### 1.1 Android 15（SDK 35）实测：OPPO PJT110

同一份 APK 在 OPPO PJT110（Android 15 / SDK 35 / arm64-v8a）上复核：

| 项目 | 实测结果 |
|---|---|
| 安装 | `Performing Streamed Install` → `Success`（`-r` 覆盖，原包同为 20261203） |
| 组件 | `dumpsys package` 中 `XimeAdminReceiver` 已注册，Action `android.app.action.DEVICE_ADMIN_ENABLED` |
| 授权态 | `Device Owner Type: -1`，Enabled Device Admins 为空 |
| `status()` | `sdk=35, is_admin=false, is_device_owner=false, can_manage=false` |
| 未授权写操作 | `hide/suspend/is_hidden` 全部 `authorized=false` |
| adb 交叉验证 | 目标包 `hidden=false suspended=false enabled=2`，与装前一致 |

Android 15 上授 DO 的真实阻塞（本机实测数据）：

- 账号 9 个（`dumpsys account | grep -c 'Account {'` → 9）；
- 用户 2 个：`UserInfo{0:...}` 与 `UserInfo{999:MultiApp}`（应用双开）；
- 私密空间未启用（若启用则同样算多用户）。

处理顺序：清空全部账号 → 关闭应用双开 → 确认 `pm list users` 只剩主用户 → 再执行 `dpm set-device-owner`。

---

## 2. 三个角色与激活链路

| 角色 | 权限来源 | 激活方式 | 本模块支持 |
|---|---|---|---|
| Device Admin（传统管理员） | 用户在「设置-安全-设备管理」手动勾选 | `dpm set-active-admin` 或 UI | 是（`lock`/`wipe`/相机/密码策略） |
| Device Owner（DO，设备所有者） | `adb shell`（uid 2000）或持有 `MANAGE_PROFILE_AND_DEVICE_OWNERS` | `adb shell dpm set-device-owner` | 是（全部能力） |
| Profile Owner（工作资料所有者） | `dpm set-profile-owner` | 同上 | 仅查询 `is_profile_owner` |

### 2.1 DO 的前置条件

`DevicePolicyManagerService.setDeviceOwner()` 会逐项检查，任一不满足直接抛 `IllegalStateException`：

1. 调用者是 shell（uid 2000）或持 `MANAGE_PROFILE_AND_DEVICE_OWNERS`；
2. 设备上**没有任何账号**（`AccountManager` 为空，含 Google/Exchange 等）；
3. **只有主用户**：无第二用户、访客、工作资料、应用双开、私密空间（Android 15 的 Private Space 也算多用户）；
4. 没有既有的 Device Owner；
5. 组件是清单里声明了 `BIND_DEVICE_ADMIN` + `android.app.device_admin` 的合法 `DeviceAdminReceiver`。

状态落盘：`/data/system/device_owner_2.xml`、`/data/system/device_policies.xml`、`/data/system/users/0/` 下的策略文件。

### 2.2 本模块为何「没授权时安装行为完全一致」

- `XimeAdminReceiver` 不覆写 `onEnabled/onDisabled/onReceive` 等任何回调，不在启动时调用 `setActiveAdmin`；
- `device_admin.xml` 的 `<uses-policies>` 为空，不申请 `limit-password`/`wipe-data` 等传统策略；
- `AdminBridge.installApk/uninstallPackage` 第一行就检查 `isDeviceOwnerApp()`，未授权不创建安装会话；
- 不调用 `setUninstallBlocked(自己)`，不设 `android:testOnly`；
- 因此未执行 `dpm set-device-owner` 时，系统根本不会加载该 receiver，安装/覆盖安装/卸载与普通 APK 一致。

---

## 3. 激活步骤（含清账号实测流程）

### 3.1 编译并安装

```bash
cd ~/build_xime_home/xime
./debug_build_secexp.sh
# 产物：out/com.qgb.xime-<VERSION_CODE>-arm64-v8a.apk

adb install -r out/com.qgb.xime-20261203-arm64-v8a.apk
```

### 3.1.1 通过远程 adb server 安装（同一局域网）

adb server 不在本机时（多台机器共用一台连着设备的机器），用 `-H/-P` 指定：

```bash
adb -H 192.168.1.6 -P 5037 devices -l
# fbc288c8  device product:PJT110 model:PJT110 device:OP5A1F

adb -H 192.168.1.6 -P 5037 -s fbc288c8 install -r out/com.qgb.xime-20261203-arm64-v8a.apk
# Performing Streamed Install / Success
```

- `-H/-P` 之后所有子命令都走远端 server，包括 `install`：APK 由本机 client 流式推给 server，**不需要先手动上传到服务器**；
- 版本不一致时报 `adb server version (41) doesn't match this client (40)`，统一用同一份 platform-tools；
- 装前确认 ABI/版本：`getprop ro.build.version.sdk`、`getprop ro.product.cpu.abi`；arm32 设备要用 `BUILD_ABIS=armeabi-v7a ./debug_build_secexp.sh` 另出包。

### 3.2 清账号（DO 硬性前置）

设置 → 用户和帐号 → 点账号 → `移除帐号` → 确认。

实测可用 adb 无人值守完成（坐标基于 1440x2560）：

```bash
adb shell am start -a android.settings.SYNC_SETTINGS
adb shell uiautomator dump /sdcard/ui.xml
# 找到 text="<账号邮箱>" 的 bounds，点其中心
adb shell input tap 500 806          # 进入账号详情
adb shell input tap 720 1278         # 移除帐号
adb shell input tap 1165 1414        # 危险弹窗里再确认「移除帐号」

adb shell dumpsys account | grep -c 'Account {'   # 必须为 0
adb shell pm list users                           # 必须只有 UserInfo{0:...}
```

### 3.3 授予 DO

```bash
adb shell dpm set-device-owner com.qgb.xime/com.kingzcheung.xime.admin.XimeAdminReceiver
# Success: Device owner set to package ComponentInfo{com.qgb.xime/com.kingzcheung.xime.admin.XimeAdminReceiver}
# Active admin set to component {com.qgb.xime/com.kingzcheung.xime.admin.XimeAdminReceiver}
```

校验：

```bash
adb shell dumpsys device_policy | grep -A3 'Device Owner'
adb shell dpm list-owners
```

### 3.4 逃生口（唯一可靠方式）

```python
import feature_admin
print(feature_admin.clear_owner())   # dpm.clearDeviceOwnerApp(包名)
```

**DO 状态下两条铁律：**

1. `adb uninstall` 会失败（`DELETE_FAILED_DEVICE_POLICY_MANAGER`），必须先 `clear_owner()`；
2. **SECEXP 必须冻结**：换 SECEXP 等于换签名，换签名后 `install -r` 报 `INSTALL_FAILED_UPDATE_INCOMPATIBLE`，而 DO 又拦住卸载，设备会被锁死。

---

## 4. RPC 调用基础

### 4.1 用本地 client_mqtt 调

```python
from client import client_mqtt

DEVICE_TOPIC = "<设备topic>"
DEVICE_KEY = "<密钥>"

def run(code):
    return client_mqtt.rpc(code, t=DEVICE_TOPIC, o=3, k=DEVICE_KEY, mb=6)

print(run("import feature_admin; r = feature_admin.status()"))
```

### 4.2 返回约定

- 所有公开函数都有 `return_json=True` 默认参数：`True` 返 JSON 字符串，`False` 返 Python dict；
- 别名：`json=False` / `j=False` 等价于 `return_json=False`；
- 失败结构统一：`{"ok": false, "op": "<名字>", "error": "..."}`；
- 未授权结构统一：`{"ok": false, "op": "...", "authorized": false, "error": "未获得设备所有者授权（需 adb 执行 dpm set-device-owner <包名>/.admin.XimeAdminReceiver）"}`；
- 成功结构：`{"ok": true, "op": "...", "authorized": true, ...}`。

### 4.3 鉴权级别

`_run(op, need, fn, return_json)` 中 `need` 决定门槛：

| need | 含义 | 涉及接口 |
|---|---|---|
| `owner` | 必须是 Device Owner | 冻结、挂起、权限、装卸、Kiosk、restriction、global/secure、VPN 等 |
| `admin` | Device Admin 或 DO | `lock`、`wipe`、相机/截屏开关、密码策略 |
| `None` | 只读，随时可用 | `status`、`is_authorized` |

---

## 5. 状态与鉴权

```python
import json, feature_admin

r = feature_admin.status(j=False)
# {"ok":true,"package":"com.qgb.xime","sdk":27,
#  "admin_component":"com.qgb.xime/com.kingzcheung.xime.admin.XimeAdminReceiver",
#  "is_admin":true,"is_device_owner":true,"is_profile_owner":false,"can_manage":true}

r = feature_admin.is_authorized(j=False)
# {"ok":true,"op":"is_authorized","owner":true,"admin":true}
```

---

## 6. 应用冻结 / 禁用（最常用）

实现是 `DevicePolicyManager.setApplicationHidden()`：包从桌面、设置、最近任务里消失，**APK 与数据保留**，
与 `pm disable-user`（shell/root 专属）不是一回事。

```python
import feature_admin

feature_admin.hide("com.tencent.mm")      # setApplicationHidden(true)
feature_admin.unhide("com.tencent.mm")    # setApplicationHidden(false)
feature_admin.disable("com.tencent.mm")   # 别名，= hide
feature_admin.enable("com.tencent.mm")    # 别名，= unhide
feature_admin.is_hidden("com.tencent.mm") # -> hidden: true/false
```

返回样例（实测）：

```json
{"ok": true, "op": "hide", "authorized": true, "package": "com.tencent.mm", "hidden": true}
```

> 注意：`hide` 不改 `enabled` 状态。用户原本手动禁用的应用（`enabled=3`），hide→unhide 后仍是禁用，
> 不会“意外恢复”。adb 侧可用 `dumpsys package <包名> | grep -E 'hidden=|enabled='` 交叉验证。

### 6.1 挂起（setPackagesSuspended）

```python
feature_admin.suspend("com.tencent.mm")     # 挂起：图标变灰，无法启动
feature_admin.unsuspend("com.tencent.mm")
feature_admin.is_suspended("com.tencent.mm")
```

| 手段 | API | 表现 |
|---|---|---|
| 冻结 | `setApplicationHidden` | 完全消失，像没装 |
| 挂起 | `setPackagesSuspended` | 仍在桌面，灰色不可用 |
| 禁用 | `pm disable-user` | shell/root 专属，DO 做不到（可退化为上面两者） |

---

## 7. 静默授权 / 撤销运行时权限

```python
import feature_admin

feature_admin.grant("com.qgb.vomqtt", "android.permission.CAMERA")     # state=1
feature_admin.deny("com.qgb.vomqtt", "android.permission.CAMERA")      # state=2
feature_admin.reset_permission("com.qgb.vomqtt", "android.permission.CAMERA")  # state=0（恢复默认）
feature_admin.permission_state("com.qgb.vomqtt", "android.permission.CAMERA")
# -> {"ok":true,"op":"permission_state","authorized":true,
#     "package":"com.qgb.vomqtt","permission":"android.permission.CAMERA","state":1}
```

常量：

```python
feature_admin.PERMISSION_DEFAULT = 0
feature_admin.PERMISSION_GRANTED = 1
feature_admin.PERMISSION_DENIED  = 2
```

### 7.1 全设备权限策略（危险）

```python
feature_admin.set_permission_policy(feature_admin.POLICY_AUTO_GRANT)  # 1：所有运行时权限自动授予
feature_admin.set_permission_policy(feature_admin.POLICY_PROMPT)      # 0：恢复询问
feature_admin.set_permission_policy(feature_admin.POLICY_AUTO_DENY)   # 2：全部拒绝
```

> `POLICY_AUTO_GRANT` 会让所有应用（含恶意应用）静默拿到相机/麦克风/定位，用完立刻恢复 `POLICY_PROMPT`。

---

## 8. 静默安装 / 卸载

```python
import feature_admin

feature_admin.install("/data/user/0/com.qgb.xime/files/update.apk", timeout_ms=120000)
# -> {"ok":true,"op":"install","session":123,"status":0,"message":""}

feature_admin.uninstall("com.example.demo", timeout_ms=60000)
```

实现要点（`AdminBridge`）：

- 走 `PackageInstaller` 会话 + 动态 `BroadcastReceiver` + 随机 token 等结果，`status=0`（`STATUS_SUCCESS`）才算成功；
- `setRequireUserAction(USER_ACTION_NOT_REQUIRED)` 用 `runCatching` 包裹，旧系统不支持只降级；
- 入口第一行检查 `isDeviceOwnerApp()`，未授权直接返回错误、**不创建会话**。

### 8.1 阻止卸载

```python
feature_admin.block_uninstall("com.example.locked", True)
feature_admin.is_uninstall_blocked("com.example.locked")
feature_admin.block_uninstall("com.example.locked", False)
```

> 不要对自己的包名调用，否则会把自己锁住，只能 `clear_owner()` 后才能卸载。

---

## 9. 设备控制

```python
feature_admin.lock()          # dpm.lockNow()，需 admin
feature_admin.reboot()        # dpm.reboot(admin)，需 DO
feature_admin.wipe("WIPE")    # dpm.wipeData(0)，恢复出厂；confirm 必须字面量 "WIPE"
feature_admin.wipe()          # 不传 confirm 只返回提示，绝不执行
```

`wipe` 的错误返回：

```json
{"ok": false, "op": "wipe", "error": "危险操作：需 confirm=\"WIPE\""}
```

---

## 10. 系统 UI / 硬件开关

```python
feature_admin.set_status_bar_disabled(True)     # 禁用状态栏（DO）
feature_admin.set_keyguard_disabled(True)       # 禁用锁屏（DO）
feature_admin.set_camera_disabled(True)         # 禁用相机（admin 即可）
feature_admin.set_screen_capture_disabled(True)# 禁止截屏/录屏（DO）
feature_admin.set_content_protection_policy(1)  # 内容保护策略（DO）
```

---

## 11. Kiosk 锁定任务模式

```python
feature_admin.set_lock_task_packages(["com.qgb.xime"])
feature_admin.is_lock_task_permitted("com.qgb.xime")   # -> permitted: true
feature_admin.set_lock_task_features(0)                # bitmask：1=HOME,2=RECENTS,4=NOTIFICATIONS,8=SYSTEM_INFO...
feature_admin.clear_lock_task_packages()
```

> 白名单只是授权；真正进入 kiosk 还需前台 Activity 调 `startLockTask()`。

---

## 12. 用户限制（UserRestriction）

```python
feature_admin.set_user_restriction("no_add_user", True)
feature_admin.set_user_restriction("no_safe_boot", True)
feature_admin.set_user_restriction("no_factory_reset", True)
feature_admin.set_user_restriction("no_install_unknown_sources", True)
feature_admin.set_user_restriction("no_debugging_features", True)
feature_admin.user_restrictions()          # 只读，返回当前生效集合
feature_admin.clear_user_restriction("no_factory_reset")
```

常用 key（`UserManager.*` 常量字符串）：

| key | 作用 |
|---|---|
| `no_add_user` | 禁止添加用户/访客 |
| `no_remove_user` | 禁止删除用户 |
| `no_safe_boot` | 禁止安全模式 |
| `no_factory_reset` | 禁止恢复出厂（配合 wipe 使用） |
| `no_install_unknown_sources` / `no_install_apps` | 禁止未知来源/全部安装 |
| `no_uninstall_apps` | 禁止卸载 |
| `no_debugging_features` | 关闭开发者选项与 adb |
| `no_config_vpn` / `no_config_location` / `no_config_wifi` | 禁止改 VPN/定位/WiFi |
| `no_usb_file_transfer` | 禁止 USB 传文件 |
| `no_outgoing_beam` | 禁止 NFC 外发 |
| `no_create_windows` | 禁止多窗口 |
| `disallow_config_private_dns` | 禁止改私人 DNS |

> 谨慎使用 `no_debugging_features`：会关掉 adb，等于把自己的调试通道也断了（此时仍可用 `clear_user_restriction` 从 RPC 恢复）。

---

## 13. 改 Settings 白名单键

```python
feature_admin.set_global("adb_enabled", "1")                 # 打开 USB 调试
feature_admin.set_global("development_settings_enabled", "1")
feature_admin.set_global("wifi_on", "1")
feature_admin.set_secure("install_non_market_apps", "1")
```

- 走 `dpm.setGlobalSetting(admin, key, value)` / `dpm.setSecureSetting(admin, key, value)`；
- 只能改系统白名单里的键（如 `adb_enabled`、`development_settings_enabled`、`wifi_on` 等），非白名单键会被系统拒绝；
- 这是免 `WRITE_SECURE_SETTINGS` 打开无线/USB 调试的常用手段。

---

## 14. 密码 / 锁屏策略

```python
feature_admin.set_password_quality(0x8000)        # PASSWORD_QUALITY_NUMERIC 等
feature_admin.set_password_min_length(6)
feature_admin.set_password_expiration_timeout(0)  # 0=不过期，单位毫秒
feature_admin.set_max_time_to_lock(30000)         # 30s 自动锁屏
feature_admin.set_max_failed_passwords_for_wipe(10)
feature_admin.set_keyguard_disabled_features(0)   # 允许哪些锁屏特性
feature_admin.set_lock_screen_info("捡到请联系 xxx")
feature_admin.set_required_password_complexity(2) # 0=NONE 1=LOW 2=MEDIUM 3=HIGH（Android 12+）
```

> `set_password_min_length` / `set_password_quality` 需 admin；`set_required_password_complexity` 需 DO 且 Android 12+。

---

## 15. 网络 / 备份 / 定位 / 其他

```python
feature_admin.set_always_on_vpn("com.example.vpn", lockdown=True)
feature_admin.clear_always_on_vpn()

feature_admin.set_metered_data_disabled(["com.example.big"], True)
feature_admin.set_backup_service_enabled(False)
feature_admin.set_location_enabled(False)
feature_admin.set_common_criteria_mode(True)

feature_admin.request_bug_report()   # 拉取 bugreport（Android 7+ 需要用户/DO 授权）
feature_admin.wifi_mac()             # -> mac: 02:00:00:00:00:00（Android 6+ 对普通应用已随机化/隐藏）
```

---

## 16. 通用反射：`call()`

`DevicePolicyManager` 还有大量方法没有单独封装，用 `call()` 直调：

```python
# 无参
feature_admin.call("lockNow")

# 一个 ComponentName 参数：types 里写 component
feature_admin.call("setStatusBarDisabled", True, types=["bool"])

# String[] 参数：types 写 strs，Python 侧传逗号分隔字符串
feature_admin.call("setPackagesSuspended", "com.a,com.b", True, types=["strs", "bool"])

# 显式类型
feature_admin.call("setRequiredPasswordComplexity", 2, types=["int"])
feature_admin.call("setGlobalSetting", "adb_enabled", "1", types=["str", "str"])
```

`types` 支持：`str` / `int` / `long` / `bool` / `component`（传 `admin()`）/ `null` / `strs`（逗号分隔 → `String[]`）。
不传 `types` 时按 `_guess_type()` 自动推断（bool/int/long/str）。

> `call()` 只做反射，不做业务校验；真正的权限门槛仍由系统判断。调用前建议先 `is_authorized()`。

---

## 17. 版本差异与已知限制

| 版本 | 差异 |
|---|---|
| Android 8.0-8.1（API 26-27） | 本模块实测环境；`setPackagesSuspended` 需 API 24+；`getWifiMacAddress` 需 DO |
| Android 9（API 28） | `transferOwnership()` 可用，可把 DO 转给别的 app |
| Android 11（API 30） | `setApplicationHidden` 对部分系统应用受限；`adb_wifi_enabled` 需 `setGlobalSetting` |
| Android 12（API 31） | 引入 `setRequiredPasswordComplexity`；`PendingIntent` 必须显式 `FLAG_MUTABLE`（本模块已处理） |
| Android 13（API 33） | 动态注册广播必须显式 `RECEIVER_EXPORTED`（本模块在 API 33+ 已处理） |
| Android 14（API 34） | `PackageInstaller` 对低 targetSdk 应用有拦截，需 `--bypass-low-target-sdk-block` 或提高 targetSdk |
| Android 15+（API 35+） | 引入细粒度 `MANAGE_DEVICE_POLICY_*` 权限；Private Space 会被当作多用户，阻塞 `set-device-owner`；实测 OPPO PJT110（SDK 35）安装/未授权零副作用均正常，但授 DO 需先清 9 个账号并关闭 MultiApp（用户 999） |

做不到的事：

- **不能 root**，也不能 `pm disable`（shell/root 专属），只能 `setApplicationHidden` / `setPackagesSuspended`；
- **不能绕过锁屏密码**（`resetPassword` 已废弃，`setPassword*` 只对无密码设备生效）；
- **不能读别的应用私有数据**（DPM 不提供该能力，需无障碍/root）；
- `wipe` 之后 DO 状态随数据一起消失，无法恢复。

---

## 18. 故障排查

| 报错 / 现象 | 原因 | 处理 |
|---|---|---|
| `Not allowed to set the device owner because there are already some accounts on the device` | 有账号 | 删掉全部账号（见 3.2） |
| `Not allowed to set the device owner because there are already several users on the device` | 多用户/访客/工作资料/双开/Private Space | `pm list users` 逐个删除，关掉双开，Android 15 关私密空间 |
| `Not allowed to set the device owner because it is already set` | 已有 DO | 先 `clear_owner()` 或用原 DO 的 `transferOwnership` |
| `Attempt to remove non-test admin` | `dpm remove-active-admin` 需要 `android:testOnly="true"` | 用 `feature_admin.clear_owner()`，不要给正式包加 `testOnly` |
| `DELETE_FAILED_DEVICE_POLICY_MANAGER` | DO 状态下 adb uninstall | 先 `clear_owner()` |
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` | 签名变了（例如改了 SECEXP） | 签名必须冻结；已锁死只能 `clear_owner()` 后卸载 |
| `SecurityException: Admin ... does not own the device` | 只激活了 admin，没设 DO | 跑 `dpm set-device-owner` |
| `setApplicationHidden` 返回 false | 目标是不允许隐藏的系统包 | 改用 `suspend`，或先 `pm` 查是否受保护 |
| RPC 调不通 | app 被杀/未启动 | `adb shell monkey -p com.qgb.xime -c android.intent.category.LAUNCHER 1` 拉起后重试 |

---

## 19. 最小演练脚本

```python
import json
from client import client_mqtt

DEVICE_TOPIC = "<设备topic>"
DEVICE_KEY = "<密钥>"

CODE = r'''
import json, feature_admin

out = {}
out["status"] = feature_admin.status(j=False)
out["auth"] = feature_admin.is_authorized(j=False)
if out["auth"].get("owner"):
    out["hide"] = feature_admin.hide("com.tencent.mm", j=False)
    out["is_hidden"] = feature_admin.is_hidden("com.tencent.mm", j=False)
    out["unhide"] = feature_admin.unhide("com.tencent.mm", j=False)
    out["grant"] = feature_admin.grant("com.qgb.vomqtt", "android.permission.CAMERA", j=False)
    out["reset"] = feature_admin.reset_permission("com.qgb.vomqtt", "android.permission.CAMERA", j=False)
r = json.dumps(out, ensure_ascii=False)
'''

print(client_mqtt.rpc(CODE, t=DEVICE_TOPIC, o=3, k=DEVICE_KEY, mb=6))
```

---

## 20. 参考

- Android Enterprise DPC 安全能力总表（Device Owner / Profile Owner 可用性对照）：
  https://developer.android.google.cn/work/dpc/security.html
- AOSP `IDevicePolicyManager.aidl`（全部系统侧方法签名）：
  https://android.googlesource.com/platform/frameworks/base/+/refs/heads/main/core/java/android/app/admin/IDevicePolicyManager.aidl
- `setDeviceOwner` 的多用户/账号失败原因排查：
  https://www.codegenes.net/blog/not-allowed-to-set-the-device-owner-because-there-are-already-several-users-on-the-device/
- DPM 委派能力（delegation scopes，可用于把部分能力转授给其他 app）：
  https://raw.githubusercontent.com/HmnDev-Tech/shevery/master/docs/device-owner.md
- Android Roles（`MANAGE_PROFILE_AND_DEVICE_OWNERS` 等角色与权限）：
  https://source.android.google.cn/docs/core/permissions/android-roles
