# RPC 环境声阈值录音（VAD 门控）

本文记录 Xime 内置的“环境声超过阈值才录音、无声跳过、长时间后台监听”能力：
采集与编码全部在 app 侧 Kotlin 实现，Python 侧只保留一个薄封装，通过 MQTT RPC 控制。

旧版本的纯 Python 实现（AudioRecord + MediaCodec 全在 Chaquopy 里跑）已经下线，源码作为历史参考保留在
`tools/xime_record/xime_record_py_legacy.py`（multi_mqtt 仓库），不要再部署——它会被 APK 内置的同名模块覆盖。

## 一、要解决的问题

1. **长期监听，但不能一直写盘**。环境大部分时间安静，整段录下来既浪费存储也浪费电量，需要“有声音才落盘”。
2. **必须能后台/锁屏工作**。Android 对后台麦克风有硬限制：没有 `microphone` 类型前台服务时，`AudioRecord` 在后台只会返回全 0 样本（实测 −120 dBFS），拿不到任何声音。
3. **麦克风前台服务只能在应用可见时启动**。Android 12+ 起，从后台（含 `BOOT_COMPLETED`）拉起 `microphone` 类型 FGS 会被直接拒绝，出错时系统甚至会把整个进程弄崩。
4. **不能给主流程增加任何成本**。RPC/MQTT 主流程是核心，录音是附加能力：没开启时必须完全静态，不占线程、不占唤醒锁、不拖慢输入法。

## 二、架构与文件

| 文件 | 职责 |
|---|---|
| `app/src/main/java/com/kingzcheung/xime/service/MicVadEngine.kt` | 采集与 VAD 判定：AudioRecord → 每帧 RMS(dBFS) → 双阈值+迟滞+hangover+pre-roll → 仅活跃段用 MediaCodec(AAC-LC)+MediaMuxer 写 `.m4a` |
| `app/src/main/java/com/kingzcheung/xime/service/MicVadService.kt` | `microphone` 类型前台服务 + `PARTIAL_WAKE_LOCK`；`companion` 里的 `@JvmStatic start/stop/status` 返回 JSON |
| `app/src/main/python/xime_record.py` | RPC 薄封装，三个函数转发到 `MicVadService` |
| `app/src/main/AndroidManifest.xml` | 注册 `MicVadService`，`foregroundServiceType="microphone"` |

调用链：

```
MQTT RPC → xime_record.start()
         → MicVadService.start(context, paramsJson)   (companion @JvmStatic)
         → ContextCompat.startForegroundService()
         → onStartCommand → startForeground(type=MICROPHONE) + WakeLock
         → MicVadEngine.start() → 新线程 "mic-vad" → AudioRecord 循环
```

所有 Kotlin 入口都放在 `companion object` 并标 `@JvmStatic`，与 `XimeAccessibilityService` 保持同一种 Python 可调用风格。

## 三、示例代码

### 3.1 RPC 最小用法

```python
import xime_record as r

r.status()                       # 未启动时直接返回 running=False，不创建任何对象
r.start()                        # 默认 /sdcard/msc，AAC-LC 32kbps / 16k / 单声道
# ... 等待环境出现声音 ...
r.status()                       # 看当前电平、已生成段数、是否正在写盘
r.stop()                         # 停止并关闭当前文件、释放唤醒锁、结束前台服务
```

### 3.2 带参数启动

```python
import xime_record as r

r.start(
    dir="/sdcard/msc",     # 输出目录（不存在会自动 mkdirs）
    start_db=-45.0,        # 起录阈值（dBFS，越大越迟钝）
    stop_db=-50.0,         # 停录阈值（必须低于 start_db，形成迟滞）
    hangover_s=2.0,        # 最后一次超阈值后再补录多久
    preroll_s=2.0,         # 起录时把触发前的这段也补进文件
    min_len_s=0.3,         # 短于此长度的段落直接丢弃（不落盘）
    max_len_s=300.0,       # 单文件最长时长，超了自动切段
    bitrate=32000,         # AAC-LC 码率
    rate=16000,            # 采样率
    frame_ms=40,           # 帧长（RMS 计算粒度）
    prefix="msc",          # 文件名前缀：{prefix}_{yyyyMMdd_HHmmss}.m4a
)
```

### 3.3 典型返回值

```python
{
  "ok": True, "running": True, "active": True,
  "file": "/sdcard/msc/msc_20261211_225848.m4a",
  "files": 2, "dropped_short": 0, "bytes": 71258,
  "last_db": -55.1, "peak_db": -5.9, "mic_silent_s": 0.1,
  "uptime_s": 31.4, "last_error": "",
  "dir": "/sdcard/msc",
  "params": {"start_db": -45, "stop_db": -50, "hangover_s": 2, "preroll_s": 2, ...}
}
```

字段含义：

| 字段 | 说明 |
|---|---|
| `running` | 采集线程是否存活 |
| `active` | 当前是否在写文件（有声音） |
| `file` | 正在写的文件；静音时为空 |
| `files` | 已成功落盘的段数 |
| `dropped_short` | 因短于 `min_len_s` 被丢弃的段数 |
| `bytes` | 已写入的 AAC 字节数 |
| `last_db` / `peak_db` | 当前 / 峰值电平（dBFS） |
| `mic_silent_s` | 收到全 0 帧的累计时长；后台无 FGS 时会持续增长，是判断“麦克风被限制”的关键指标 |
| `last_error` | 初始化 / 写入失败原因 |

`MicVadEngine` 每 2 秒回调一次统计（用于刷新通知栏），每 5 秒把快照写到 `<dir>/rec_state.json`，进程被杀后可以据此判断最后状态。

### 3.4 从 Java/Kotlin 直接调用

```kotlin
val json = MicVadService.start(context, """{"dir":"/sdcard/msc","start_db":-40}""")
val status = MicVadService.status()
MicVadService.stop(context)
```

## 四、期望行为

### 4.1 VAD 状态机

```
        db >= start_db                db < stop_db 且持续 hangover_s
静音 ──────────────────▶ 活跃 ────────────────────────────────▶ 静音
  │                        │
  └─ 帧写入 pre-roll 环形缓冲   └─ PCM → MediaCodec(AAC) → MediaMuxer
     （不建文件、不编码）           写 .m4a；超过 max_len_s 自动切段
```

- 起录时把 pre-roll 环形缓冲（默认 2 秒）连同触发帧一起写进新文件，保证开头不被截断。
- 停录用更低的 `stop_db`（默认比 `start_db` 低 5 dB）+ `hangover_s`，避免说话间隙被切成碎片。
- 段落短于 `min_len_s` 直接 `abort()` 删除，只计 `dropped_short`，不浪费闪存。
- 环形缓冲与 PCM 转字节的 `scratch` 都是启动时一次性分配，稳态零分配，长时监听不会 GC 抖动。

### 4.2 实测基准（OPPO PJT110 / Android 15 / arm64-v8a）

| 场景 | 结果 |
|---|---|
| 纯静音 12 秒 | 0 个文件，`mic_silent_s≈0`（说明麦克风正常、只是没声音） |
| 有声 40 秒 | 约 168 KB，`MediaMetadataRetriever` 校验 `audio/mp4` |
| 本次回归 | 2 段共 152 KB，其中一段时长 20224 ms、MIME `audio/mp4` |
| 服务形态 | `isForeground=true`、`types=0x00000080`（即 `FOREGROUND_SERVICE_TYPE_MICROPHONE`） |
| 唤醒锁 | `ACQ com.qgb.xime:MicVad (partial)` → 停止后立即 `REL` |

### 4.3 后台 / 锁屏

- 应用在前台时调用 `start()`，之后退到后台、锁屏都能持续采集（FGS 保证）。
- 若在后台调用且系统拒绝，`MicVadService.start()` 捕获异常返回：

```json
{"ok": false, "running": false, "need_foreground": true, "last_error": "启动麦克风前台服务失败：..."}
```

调用方看到 `need_foreground=true` 应等应用回到可见状态再重试，而不是反复从后台硬启（会弄崩进程）。

## 五、零开销设计（未开启时不拖慢系统）

这是本功能的硬约束：RPC 未启动、或未调用 `start()` 时，新增代码必须完全静态。

- 没有新增 `BOOT_COMPLETED` 接收器、ContentProvider、`Application.onCreate` 钩子或静态初始化块；
- `MicVadService` 只在 `startForegroundService` 时被实例化，没调用就连对象都没有；
- 采集线程、`AudioRecord`、`MediaCodec`、`MediaMuxer`、`PARTIAL_WAKE_LOCK` 全部在 `onStartCommand` 内创建，`stop()/onDestroy` 立即释放；
- 服务返回 `START_NOT_STICKY`，被系统杀掉后不会自行复活重试；
- 状态查询 `status()` 只读一个 `@Volatile` 引用，未启动时返回固定 JSON，不触碰任何系统服务。

设备验证命令（RPC 未开启时三条都应为空）：

```bash
adb shell dumpsys activity services com.qgb.xime | grep -E 'MicVadService|BackgroundCaptureService'
adb shell dumpsys power | grep -i micvad
adb shell "cat /proc/$(adb shell pidof com.qgb.xime)/task/*/comm | grep -i mic"
```

`stop()` 之后同样应满足：服务记录数为 0、无活跃唤醒锁、无 `mic-vad` 线程。

## 六、与旧版（BackgroundCaptureService / 纯 Python）的关系

历史上一度借用通用后台采集服务 `BackgroundCaptureService`（`camera|microphone|location|mediaPlayback`）来获得后台麦克风权限，问题有三：

1. 它同时声明了相机/定位等类型，语义不专一，权限与系统审查面更大；
2. 它的生命周期被多个功能共用，录音停止会误伤其他功能；
3. 从后台启动它同样受 Android 12+ 限制，曾把 Xime 进程直接弄崩。

因此现在改为独立的 `MicVadService`，只管麦克风，只由 RPC 显式启动。旧的 `BackgroundCaptureService` 保持原样不动，两者互不启动对方。

## 七、编码选择：为什么是 AAC-LC 而不是 Opus

- MediaCodec 的 AAC-LC 编码器在 Android 上是标配，`MediaMuxer` 直接支持 MPEG-4 容器；
- Opus 在 Android 上只有**解码**是标配，编码器并非所有设备都有，当唯一方案会踩兼容坑；
- 16k 单声道 32 kbps 的语音场景下，AAC-LC 体积与 Opus 差距不大，省电与稳定性更重要。

## 八、验证与故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `mic_silent_s` 持续增长、文件全静音 | 后台没有 `microphone` 类型 FGS | 先让应用可见再 `start()` |
| `start()` 返回 `need_foreground=true` | 从后台启动被系统拒绝 | 等可见后重试 |
| `ok=false` 且 `last_error` 含 `AudioRecord 初始化失败` | 麦克风被占用或无 `RECORD_AUDIO` | 检查权限与其他录音应用 |
| 有声音但不出文件 | `start_db` 过高 / `min_len_s` 过大 | 降低阈值或缩短最短时长 |
| 文件能生成但无法播放 | 编码器异常被 `endSegment` 捕获 | 看 `last_error`，检查是否中途 `stop()` 打断 |

## 九、参数默认值

| 参数 | 默认 | 范围 |
|---|---|---|
| `dir` | `/sdcard/msc` | 任意可写目录 |
| `rate` | 16000 | 8000–48000 |
| `frame_ms` | 40 | 10–200 |
| `start_db` | −45 | dBFS |
| `stop_db` | −50 | 必须低于 `start_db` |
| `hangover_s` | 2 | ≥0 |
| `preroll_s` | 2 | 0–10 |
| `min_len_s` | 0.3 | ≥0 |
| `max_len_s` | 300 | ≥5 |
| `bitrate` | 32000 | 8000–192000 |
| `prefix` | `msc` | 文件名前缀 |
