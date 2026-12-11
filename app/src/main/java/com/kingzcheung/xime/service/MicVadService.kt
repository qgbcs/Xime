package com.kingzcheung.xime.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.kingzcheung.xime.MainActivity
import com.kingzcheung.xime.R
import org.json.JSONObject

/**
 * 环境声阈值录音（VAD）专用麦克风前台服务。
 *
 * 只有 RPC 显式调用 [start] 才会创建：未调用时没有实例、线程、唤醒锁、监听器，
 * 不参与开机广播，不参与 Application 初始化，对耗电和系统性能零影响。
 *
 * 麦克风类型必须是前台服务，否则 Android 在后台/锁屏只返回全 0 的音频；
 * 而这类服务又必须在应用可见时启动，所以从后台调用失败时返回
 * ``need_foreground=true``，由调用方决定是否等用户回到界面再试。
 */
class MicVadService : Service() {

    private var wakeLock: PowerManager.WakeLock? = null
    private var engine: MicVadEngine? = null
    private var lastNotifyAt = 0L

    /** 是否已成功进入前台（麦克风类型）：一旦成功，后台恢复采集不再需要重新校验许可。 */
    @Volatile
    private var fgReady = false

    /** 最近一次前台启动失败原因（供 Python 侧读取并做退避）。 */
    @Volatile
    private var lastStartError = ""

    override fun onCreate() {
        super.onCreate()
        instance = this
        createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_PAUSE -> {
                pauseEngine()
                return START_NOT_STICKY
            }

            ACTION_STOP -> {
                stopEngine()
                stopSelf()
                return START_NOT_STICKY
            }

            ACTION_START -> {
                // Android 14+ 后台不允许启动麦克风类型前台服务，失败只降级，绝不抛穿主线程导致整个进程（含输入法）崩溃
                if (!startAsForeground()) {
                    lastStartError = "need_foreground"
                    stopEngine()
                    stopSelf()
                    return START_NOT_STICKY
                }
                lastStartError = ""
                acquireWakeLock()
                val params = intent.getStringExtra(EXTRA_PARAMS) ?: "{}"
                val e = engine ?: MicVadEngine { stats -> updateNotification(stats) }.also {
                    engine = it
                    engineRef = it
                }
                updateNotification(e.start(params))
            }

            else -> if (engine == null) {
                stopSelf()
                return START_NOT_STICKY
            }
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        if (instance === this) instance = null
        fgReady = false
        stopEngine()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    /** 暂停采集但保留前台服务：拔电时用，重启恢复不需新的前台启动许可。 */
    fun pauseEngine(): JSONObject {
        val e = engine
        engine = null
        if (engineRef === e) engineRef = null
        try {
            e?.stop()
        } catch (_: Throwable) {
        }
        releaseWakeLock()
        try {
            getSystemService(NotificationManager::class.java).notify(
                NOTIFICATION_ID,
                buildNotification("已暂停（未插电）· 不采集")
            )
        } catch (_: Throwable) {
        }
        return JSONObject().put("ok", true).put("running", false).put("paused", true)
    }

    /** 前台服务已存在时的恢复入口：不重新 startForegroundService，避开后台启动限制。 */
    fun resumeEngine(paramsJson: String): JSONObject {
        // 已经成功进过前台就不重复 startForeground：避免二次校验在后台态失败
        if (!fgReady && !startAsForeground()) {
            return JSONObject()
                .put("ok", false)
                .put("running", false)
                .put("active", false)
                .put("need_foreground", true)
                .put("last_error", "麦克风前台服务需应用在前台：" + lastStartError)
        }
        acquireWakeLock()
        val e = engine ?: MicVadEngine { stats -> updateNotification(stats) }.also {
            engine = it
            engineRef = it
        }
        val snap = e.start(paramsJson)
        updateNotification(snap)
        return snap
    }

    private fun stopEngine() {
        val e = engine
        engine = null
        if (engineRef === e) engineRef = null
        try {
            e?.stop()
        } catch (_: Throwable) {
        }
        releaseWakeLock()
    }

    private fun startAsForeground(): Boolean {
        return try {
            val n = buildNotification("正在准备麦克风…")
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(NOTIFICATION_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
            } else {
                startForeground(NOTIFICATION_ID, n)
            }
            fgReady = true
            true
        } catch (t: Throwable) {
            // 典型：SecurityException / ForegroundServiceStartNotAllowedException（后台启动麦克风 FGS）
            lastStartError = "need_foreground:" + t.javaClass.simpleName
            false
        }
    }

    private fun buildNotification(text: String): Notification =
        NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher_foreground)
            .setContentTitle("环境声监听")
            .setContentText(text)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setContentIntent(
                PendingIntent.getActivity(
                    this,
                    0,
                    Intent(this, MainActivity::class.java),
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
            )
            .build()

    /** 通知栏进度只做低频刷新（≥1.5s），避免无谓地打扰系统 UI。 */
    private fun updateNotification(stats: JSONObject) {
        val now = System.currentTimeMillis()
        if (now - lastNotifyAt < 1500) return
        lastNotifyAt = now
        try {
            getSystemService(NotificationManager::class.java)
                .notify(NOTIFICATION_ID, buildNotification(notificationText(stats)))
        } catch (_: Throwable) {
        }
    }

    private fun notificationText(s: JSONObject): String {
        val err = s.optString("last_error")
        if (err.isNotEmpty()) return "异常：" + err.take(60)
        val files = s.optInt("files")
        val db = Math.round(s.optDouble("last_db", -120.0)).toInt()
        return if (s.optBoolean("active")) {
            "录音中 · $db dBFS · 已存 $files 段"
        } else {
            "监听中（静音不落盘）· $db dBFS · 已存 $files 段"
        }
    }

    private fun acquireWakeLock() {
        if (wakeLock?.isHeld == true) return
        try {
            val power = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = power.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "$packageName:MicVad").apply {
                setReferenceCounted(false)
                acquire()
            }
        } catch (_: Throwable) {
            wakeLock = null
        }
    }

    private fun releaseWakeLock() {
        wakeLock?.let { if (it.isHeld) it.release() }
        wakeLock = null
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL_ID, "环境声监听", NotificationManager.IMPORTANCE_LOW).apply {
                description = "RPC 开启阈值录音时显示，静音期间不写盘"
                setShowBadge(false)
            }
        )
    }

    companion object {
        private const val CHANNEL_ID = "mic_vad"
        private const val NOTIFICATION_ID = 1145
        private const val ACTION_START = "com.kingzcheung.xime.action.MIC_VAD_START"
        private const val ACTION_STOP = "com.kingzcheung.xime.action.MIC_VAD_STOP"
        private const val ACTION_PAUSE = "com.kingzcheung.xime.action.MIC_VAD_PAUSE"
        private const val EXTRA_PARAMS = "params"

        @Volatile
        private var engineRef: MicVadEngine? = null

        @Volatile
        private var instance: MicVadService? = null

        /** RPC 入口：暂停采集（保留前台服务），用于拔电急停。 */
        @JvmStatic
        fun pause(context: Context): String {
            val s = instance
            if (s == null) {
                val snap = engineRef?.stop()
                return (snap ?: idleSnapshot()).toString()
            }
            return try {
                s.pauseEngine().toString()
            } catch (t: Throwable) {
                failure(t)
            }
        }

        /** RPC 入口：恢复采集；服务不在时回退为前台启动。 */
        @JvmStatic
        fun resume(context: Context, paramsJson: String): String {
            val s = instance
            if (s == null) return start(context, paramsJson)
            return try {
                s.resumeEngine(paramsJson.ifBlank { "{}" }).toString()
            } catch (t: Throwable) {
                failure(t)
            }
        }

        private fun failure(t: Throwable): String = JSONObject()
            .put("ok", false)
            .put("running", false)
            .put("active", false)
            .put("need_foreground", true)
            .put(
                "last_error",
                "麦克风前台服务不可用：" + t.javaClass.simpleName + ": " + (t.message ?: "").take(160)
            )
            .toString()

        /** RPC 入口：启动服务并等 AudioRecord 初始化结果（最多 2s）。 */
        @JvmStatic
        fun start(context: Context, paramsJson: String): String {
            val current = engineRef
            if (current != null && current.isRunning()) return current.snapshot().toString()
            return try {
                val intent = Intent(context, MicVadService::class.java).apply {
                    action = ACTION_START
                    putExtra(EXTRA_PARAMS, paramsJson.ifBlank { "{}" })
                }
                ContextCompat.startForegroundService(context, intent)
                val deadline = System.currentTimeMillis() + 2000
                while (System.currentTimeMillis() < deadline) {
                    val snap = engineRef?.snapshot()
                    if (snap != null && (snap.optBoolean("running") || snap.optString("last_error").isNotEmpty())) {
                        return snap.toString()
                    }
                    try {
                        Thread.sleep(50)
                    } catch (_: InterruptedException) {
                        break
                    }
                }
                (engineRef?.snapshot() ?: idleSnapshot()).toString()
            } catch (t: Throwable) {
                JSONObject()
                    .put("ok", false)
                    .put("running", false)
                    .put("active", false)
                    .put("need_foreground", true)
                    .put(
                        "last_error",
                        "启动麦克风前台服务失败：" + t.javaClass.simpleName + ": " + (t.message ?: "").take(160)
                    )
                    .toString()
            }
        }

        /** RPC 入口：停止录音并结束前台服务。 */
        @JvmStatic
        fun stop(context: Context): String {
            val snap = engineRef?.stop()
            try {
                context.stopService(Intent(context, MicVadService::class.java))
            } catch (_: Throwable) {
            }
            return (snap ?: idleSnapshot()).toString()
        }

        /** RPC 入口：查询状态（未启动时返回 running=false，不创建任何对象）。 */
        @JvmStatic
        fun status(): String = (engineRef?.snapshot() ?: idleSnapshot()).toString()

        private fun idleSnapshot(): JSONObject = JSONObject()
            .put("ok", true)
            .put("running", false)
            .put("active", false)
            .put("files", 0)
            .put("bytes", 0)
            .put("last_db", -120.0)
            .put("last_error", "")
            .put("note", "未启动")
    }
}
