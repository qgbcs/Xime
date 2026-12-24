# OPPO 流体云胶囊（手电筒）调查

> 调查时间：2026-12-24  
> 设备：OPPO PJT110（Android 15 / ColorOS V15.0.0）  
> 结论一句话：顶部胶囊是 ColorOS「流体云」（内部代号 Seedling）功能，手电筒这一套完全由 SystemUI 内部实现；普通 app 没有直接创建流体云卡片/胶囊的系统权限，但当前 ROM 的手电筒事件存在一个「伪造通知 extras」的内部路径可被普通 app 触发（未公开、仅固定手电筒卡片，不建议生产使用）。

## 1. 现象

- 打开系统手电筒后，状态栏顶部中间出现深色胶囊提示，点击后展开卡片，显示「已开启 / 手电筒 / 关闭」；关闭后胶囊消失。
- 其他品牌/原生 Android 手机没有同样的顶部提示，本次需要确认：
  1. 这是怎么实现的；
  2. 普通 app 有没有权限；
  3. `plugins/python_feature/feature_notification.py` 能否创建「这种胶囊 + 任意按钮」；
  4. 胶囊内部是否只能放按钮，能否放其他控件。

## 2. 调查方法

- 真机拉取 APK：
  - `/system_ext/priv-app/SystemUI/SystemUI.apk`（约 84 MB）
  - `/system_ext/app/OplusGestureUI/OplusGestureUI.apk`（约 25 MB，`com.oplus.gesture`，versionName 8.5.0）
- 本机 Windows 无 Android 反编译工具，上传到远程 pty 机器 `/root/apk_an/`，安装 jadx 1.5.1，抽取相关 `classes3/5/6.dex` 反编译为 Java。
- 真机侧取证：
  - `dumpsys notification --noredact` 查看系统手电筒通知的包名、id、channel、extras、actions、contentView；
  - `dumpsys package com.android.systemui` / `cmd package query-services -a com.oplus.seedlingservice.action.SEEDLING_SERVICE` 查看服务与权限保护级别；
  - `aapt2 dump badging` 查看 OplusGestureUI 版本与权限；
  - 截图与 `logcat` 辅助验证。
- 实测验证：用普通 debug 签名 app（`com.qgb.xime`，uid 10423）通过 RPC 发带特定 extras 的通知，观察是否出现胶囊；随后取消通知并删除测试 channel，确认胶囊消失。

## 3. 实现链路（反编译结果）

### 3.1 OplusGestureUI：只负责触发硬件手电筒，不发胶囊

- 类：`com.oplus.gesture.flashlight.FlashLightService`
- 接收 `com.oplus.flashlight.ACTION_OPEN` / `com.oplus.flashlight.ACTION_CLOSE` 广播后控制手电筒；它本身不创建顶部胶囊通知。
- 该应用声明了 `WRITE_SECURE_SETTINGS`、`STATUS_BAR_SERVICE`、`DEVICE_POWER`、`ACCESS_KEYGUARD_SECURE_STORAGE` 等系统级权限，属于预装特权应用。

### 3.2 SystemUI 发通知：FlashlightNotification

- 类：`com.oplus.systemui.statusbar.notification.flashlight.FlashlightNotification`（`CoreStartable` / `FlashlightListener`）
- 监听 SystemUI 的 `FlashlightController`；手电筒开启时发布常驻通知：
  - 通知 id：`10011`，channel：`FLA`，分组：`手电筒`
  - `setOngoing(true)`、`setOnlyAlertOnce(true)`
  - 自定义通知布局：`layout_flashlight_notification`，右侧 `tv_switch` 点击发送广播 `com.android.systemui.ACTION_SWITCH_FLASHLIGHT`（携带 `intent_extra_flashlight`）
  - **关键 extras**：
    - `seedling_event = "flashlightEvent"`
    - `flashlightState = true/false`
    - `SYSUI_HIGH_KEY = "SYSUI_HIGH_ENABLE"`
    - `android.substName = "手电筒"`、`flashlightTitle` 等
  - 监听手电筒状态变化增删/更新通知；点击通知上的开关或胶囊卡片中的按钮都会走 `FlashlightController.setFlashlightFromUser(...)`；从通知关闭后延迟约 3 秒取消通知。
- `SYSUI_HIGH_KEY` 在 `OpNotificationUtils` 中只有系统/phone uid 才会被当作高优先级处理，普通 app 伪造该字段无效。

### 3.3 SystemUI 拦截通知并转交流体云：NotificationListenerExtImpl

- 核心调用：`NotificationListener.lambda$onNotificationPosted$1` 中：
  ```java
  if (mNotificationListenerExt.onDelayNotificationPost(statusBarNotification, rankingMap, mNotificationHandlers, this)
      || mNotificationListenerExt.onInterceptNotificationPosted(statusBarNotification, rankingMap, mNotificationHandlers)) {
      return;
  }
  ```
- `NotificationListenerExtImpl.onInterceptNotificationPosted` 判断：
  - `seedlingPluginManager.isPluginAvailable()`
  - 通知 extras 的 `seedling_event`：
    - 值为 `"flashlightEvent"` 时调用 `flashlightSeedling.updateFlashlightSeeding(context, 1)`，返回 `true`（拦截普通通知）
    - 值为 `"flashlightTitleEvent"` 时根据 extras 更新标题/状态，返回 `true`
  - 若 `FlavorOneFeatureOption.isSupportMiniCapsule()` 且 `FlavorOneCapsuleController.isFlashlightCapsuleEnabled()` 开启，则返回 `false`，让普通通知照常显示并配合 mini capsule。
- **注意**：此判断只看通知 extras，没有校验发送方包名、uid 或签名（见第 5 节实测）。

### 3.4 FlashlightSeedling + StartSeedlingService：SystemUI 内部 Messenger 通信

- 类：`com.oplus.systemui.statusbar.notification.flashlight.seeding.FlashlightSeedling`
- `StartSeedlingService` 绑定 SystemUI 自己的服务：
  - Action：`com.oplus.seedlingservice.action.SEEDLING_SERVICE`
  - 组件：`com.android.systemui/com.oplus.systemui.seedlingservice.baseservice.BaseService`
  - 所需权限：`com.oplus.seedlingservice.permission.BASE_SERVICE`，真机 `dumpsys package` 显示 `prot=signature|privileged`
- 用 `Messenger` 发送 `Message.what = 1`，Bundle 内容：`SEEDLING_EVENT=flashlightEvent`、`flashlightState=1/2`（1=开，2=关）；`updateFlashlightSeeding` 在 ON 时直接上报，OFF 时延时约 5 秒上报。
- 注册 `Message.what = 2` 的返回监听：卡片点击开关后回调 `FlashlightController.setFlashlightFromUser(true/false)`，真正开关硬件手电筒。

### 3.5 流体云卡片与控件：FlashlightTip / NormalTip / Seedling

- 类：`com.oplus.systemui.seedlingservice.flashlight.FlashlightTip`，继承 `NormalTip`：
  - `getEventCode() = "flashlightEvent"`
  - `getServiceId() = "268451919"`
  - `getSeedlingAction() = "pantanal.intent.business.app.system.FLASH_LIGHT"`
  - 数据字段：`name=手电筒`、`lightDes=已开启/已关闭`、`switchDes=关闭/开启`、`isOpen=true/false`、`lgLightSwitchImg/smLightSwitchImg=open.png/close.png`
  - `SeedlingCardOptions` 指定状态栏宿主/面板/胶囊（`requestShowPanel`、`remindType` 等；官方文档注明 `requestShowPanel` 需要 OPPO 白名单才生效）
  - `handleClick(Bundle, Messenger)` 解析 `switch=true/false`：更新 UI、回发 `what=2`、安排约 5 秒后取消卡片。
- 胶囊/卡片承载：`com.oplus.systemui.statusbar.seeding.*`（`SeedlingPluginManager`、`CapsulePluginContainer`、`OplusSeedlingCardController`、`StartSeedlingService`、`SeedlingProvider` 等）以及 `com.oplus.systemui.capsule.*`（`FlavorOneCapsuleController`、`StateMonitor` 等）；状态机在 `com.oplus.systemui.seedlingservice.*`（`StateManager`、`UiData`、`CardState`、`EventDispatch`、`EventParse`）。
- SystemUI 内还打包了 `com.oplus.pantanal.seedling.*`（`SeedlingCardOptions`、`SeedlingTool`、`SeedlingCardEventProvider` 等）客户端/协议类。

### 3.6 关键类索引

| 作用 | 类 |
|---|---|
| 手电筒系统通知发布 | `com.oplus.systemui.statusbar.notification.flashlight.FlashlightNotification` |
| 通知拦截/转流体云 | `com.oplus.systemui.statusbar.NotificationListenerExtImpl` |
| 内部事件上报/回传 | `...flashlight.seeding.FlashlightSeedling`、`...statusbar.seeding.StartSeedlingService` |
| 流体云手电筒卡片 | `...seedlingservice.flashlight.FlashlightTip`、`...seedlingservice.tip.NormalTip` |
| 流体云卡片配置 | `com.oplus.pantanal.seedling.update.SeedlingCardOptions` |
| 胶囊容器/插件状态 | `...statusbar.seeding.SeedlingPluginManager`、`...capsule.FlavorOneCapsuleController` |

## 4. 普通 app 到底有没有权限？

### 4.1 直接调用 Seedling / 流体云：没有普通权限

- 直接绑定 `BaseService` 需要 `com.oplus.seedlingservice.permission.BASE_SERVICE`，保护级别为 `signature|privileged`，普通签名 app 无法获得，用户也无法在设置中授予。
- 官方接入方式是 OPPO 开放平台的「泛在服务 / 流体云（Seedling）」体系：
  - 需认证开发者，向 OPPO 申请授权码、意图、服务 ID；
  - 接入 `SeedlingSupportSDK`（AAR），用 Pantanal DevStudio 开发 UPK 卡片工程（`config.json` + 页面模板 + 数据填充）；
  - 官方文档明确「申请泛在卡片服务请联系 OPPO」，且 `requestShowPanel` 等需要 OPPO 加白名单；
  - 手机「设置 → 通知与控制中心 → 流体云」里只列出系统支持/白名单应用，用户可单独开关。
- 结论：普通 app 没有「直接创建流体云胶囊/任意卡片」的系统权限，必须走 OPPO 开放平台接入 + 白名单。

### 4.2 实测：手电筒事件存在内部通知 extras 通道

由于 `onInterceptNotificationPosted` 不校验包名/签名，普通 debug 签名的 `com.qgb.xime`（uid 10423）发了一条普通通知：

- channel：`xime_seed_test`；`setOngoing(true)`
- extras：`seedling_event=flashlightEvent`、`flashlightState=true`、`SYSUI_HIGH_KEY=SYSUI_HIGH_ENABLE`

结果：

- 状态栏顶部出现与系统手电筒一致的流体云胶囊（手电筒图标 + 「已开启」）；
- 点击胶囊展开为「已开启 / 手电筒 / 关闭」卡片；
- 测试结束后调用 `NotificationManager.cancel(99001)` 并删除测试 channel，约 5 秒后胶囊消失，恢复原界面（期间未点击「关闭/开启」开关）。

结论：

- 这条**内部手电筒事件路径**只需要普通 `POST_NOTIFICATIONS` 权限（运行时权限），不需要 OPPO 签名/特权权限；
- 但它是未公开实现细节，只能触发系统内置的固定手电筒卡片，不能自定义标题/按钮/控件；可能出现「UI 显示已开启但实际灯未开」等状态不一致；未来 ROM 也可能增加包名/白名单校验，不建议作为正式能力依赖。

### 4.3 和原生 Android 的关系

- Android 15/16 正在标准化类似能力：Live Updates / promoted ongoing notifications（`setRequestPromotedOngoing`、`POST_PROMOTED_NOTIFICATIONS`），由系统决定是否在状态栏/锁屏展示胶囊；普通 app 不能自定义胶囊外观。
- 本机为 ColorOS V15.0.0 / Android 15，流体云主要由 OPPO 自有 Seedling 实现；据公开报道 ColorOS 16 已完整接入 Android 16 原生 Live Updates API，按谷歌实时活动规范开发的应用可直接适配流体云。

## 5. 胶囊/卡片能放什么控件？

| 层级 | 能否放按钮/控件 |
|---|---|
| 状态栏顶部胶囊本身 | 不能放任何按钮或其他控件；只显示图标 + 短状态文案（如手电筒图标 + 已开启/已关闭），点击/长按展开卡片 |
| 展开后的流体云卡片（官方 Seedling/UPK） | 不是只能放按钮；按模板/UPK 可放文本、图标/图片、进度条、强调信息、按钮、开关、点击区域等，但受 OPPO 模板与白名单约束 |
| 手电筒内置卡片（含 4.2 的 extras 触发方式） | 固定 UI：图标 + 已开启/已关闭 + 关闭/开启开关；无法自定义按钮或控件 |
| 普通 Android 通知（`feature_notification.py`） | 仅标准通知控件；本模块只暴露最多 3 个 `addAction` 按钮（文字+图标+点击动作），不能放输入框/滑块等其他控件，也不会变成流体云胶囊 |

## 6. feature_notification.py 能力评估

- 远程 pty 仓库为浅克隆/grafted，历史只有 `ca43e0d feat(notification): 新增 RPC 自定义通知与按钮，支持长期驻留及 Toast 时长配置` 一个可见提交。
- 提交说明的设计目标：**不改动 APK Kotlin 代码、不重新编译 APK**，在 `plugins/python_feature/feature_notification.py` 用纯 Python 热更新，基于 `NotificationCompat.Builder` + `NotificationChannel` 发通知，按钮/内容点击通过 `PendingIntent.getActivity` 指向 `ShortcutActionActivity` 回到 Python；`persistent` 强制 ongoing/autoCancel=false，按钮默认不 dismiss；Toast 仅支持短/长两档。
- 代码能力：
  - `notify(title, text, id, buttons, importance, persistent, ongoing, auto_cancel, toast_duration_ms, silent, only_alert_once, big_text, sub_text, timeout_ms, tap, small_icon, color)`；
  - `buttons` 最多取 3 个，转为 `builder.addAction(icon_res, label, pending)`（[feature_notification.py](../../plugins/python_feature/feature_notification.py) 第 180-232、380-385 行）；
  - 支持默认按钮处理器 `on_button`（记录 last_action、Toast、按 dismiss 取消通知）和自定义 `module/func/args` 动作；
  - **没有** `RemoteViews` / `setCustomContentView`、没有 Seedling/流体云 API、没有写入 `seedling_event` 等系统 extras。
- 实测（2026-12-24）：在手机执行用户示例代码（`id=4250`、`persistent=True`、按钮「按钮A」「关闭」）：
  - 返回 `ok=true`、`buttons=["按钮A","关闭"]`、`ongoing=true`、`auto_cancel=false`、`channel_id="xime_custom_high"`；
  - `dumpsys notification`：`pkg=com.qgb.xime id=4250 channel=xime_custom_high ... contentView=null flags=ONGOING_EVENT actions=2`，无 `seedling_event`；
  - 结论：生成的是普通高优先级常驻通知，**不是流体云顶部胶囊**；测试后已取消通知 4250。
- 如需让 `feature_notification.py` 支持更多能力：
  - 普通通知内放进度条/图片/自定义布局：需在 Python/Kotlin 侧增加对应 NotificationCompat style 或 `RemoteViews`（仍然只是普通通知，不是胶囊，且自定义布局通常需要布局资源）；
  - 想显示官方流体云胶囊/任意卡片：只能走 OPPO 开放平台 Seedling 接入 + 白名单（或后续系统升级到支持 Android 16 Live Updates API 的版本，按原生规范发 promoted ongoing 通知，外观仍由系统决定）；
  - 仅伪造 `seedling_event=flashlightEvent` 只能触发固定的手电筒卡片，无法实现「胶囊 + 任意按钮」。

## 7. 参考资料

- [ColorOS 15 流体云介绍](https://www.coloros.com/article/A00000075/)
- [OPPO 支持 - 流体云功能介绍](https://support.oppo.com/cn/self-service/#/articleDetail/?aid=2212889&t=1796772021440)
- [OPPO 开放平台 - 流体云卡片设置项](https://open.oppomobile.com/documentation/page/info?id=13330)
- [OPPO 开放平台 - 快速开始（泛在服务）](https://open.oppomobile.com/documentation/page/info?id=12639)
- [OPPO 开放平台 - 工程接入（SeedlingSupportSDK）](https://open.oppomobile.com/documentation/page/info?id=12719)
- [OPPO 开放平台 - 方案选型](https://open.oppomobile.com/documentation/page/info?id=13572)
- [ColorOS 16 流体云接入 Android 16 Live Updates API 报道](https://tech.sina.cn/2025-10-17/detail-infufcyi6091190.d.html?vt=4&cid=79649&node_id=79649)
- [一加社区 - 流体云设置方法](https://bbs.oneplus.com/thread/1744522583698571273)
