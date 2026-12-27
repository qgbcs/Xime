package com.kingzcheung.xime.ui.shortcut

import android.app.Activity
import android.content.Context
import android.content.pm.ShortcutManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import com.chaquo.python.Python
import com.kingzcheung.xime.util.RpcUiController
import com.kingzcheung.xime.util.ToastQueue
import org.json.JSONObject

/**
 * 桌面“动作”快捷方式宿主：无界面、不驻留。
 *
 * extras 约定：
 * - python_module：Python 模块名，如 midea_ui；
 * - python_func：模块函数名，签名 func(applicationContext, argsJson) -> str；
 * - python_args：JSON 字符串，原样交给 Python；
 * - python_module_label：图标标签，只用来拼“xxx 已点击”。
 *
 * 同时承接抽屉 activity-alias 的无 extra 入口：别名组件名映射为默认动作
 * （ScreenOffAlias -> feature_shortcut.run_screen_off_action，
 *   TimeToastAlias -> feature_shortcut.show_time_action）。
 * Python 返回 “silent:xxx” 时视为成功但不额外弹“已执行”Toast，由动作自己负责提示。
 *
 * 点击后立刻 finish，动作在后台线程执行；结果写入
 * RpcUiController.setState("shortcut_action.last_result", ...)，失败只 Toast。
 * 边缘功能：任何异常都只记录，不影响 MQTT/HTTP 主流程。
 */
class ShortcutActionActivity : Activity() {

    companion object {
        const val EXTRA_MODULE = "python_module"
        const val EXTRA_FUNC = "python_func"
        const val EXTRA_ARGS = "python_args"
        const val EXTRA_LABEL = "python_module_label"
        private const val SILENT_PREFIX = "silent:"

        /** 点击后多久还没人为这次点击弹过 Toast，就自己补一条。 */
        private const val FEEDBACK_DELAY_MS = 300L

        /** 冷启动等 Python 就绪的上限：超时就当失败提示，不无限等。 */
        private const val PYTHON_READY_TIMEOUT_MS = 15_000L

        /** 抽屉别名没有 extra：按别名组件名给默认 Python 动作。 */
        private fun aliasAction(className: String): Pair<String, String>? =
            when (className.substringAfterLast('.')) {
                "ScreenOffAlias" -> "feature_shortcut" to "run_screen_off_action"
                "TimeToastAlias" -> "feature_shortcut" to "show_time_action"
                else -> null
            }

        /**
         * 点击瞬间的触觉反馈。
         *
         * 首次点击要冷加载 Python 模块（有时还要扫蓝牙连空调），几秒内界面上什么都不发生，
         * 用户会以为没点中而反复点击；所以先震一下。取不到震动器、没有 VIBRATE 权限
         * 或机型不支持都只跳过，绝不影响动作本身的执行。
         */
        fun vibrateFeedback(context: Context) {
            try {
                val vibrator = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    (context.getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as? VibratorManager)
                        ?.defaultVibrator
                } else {
                    @Suppress("DEPRECATION")
                    context.getSystemService(Context.VIBRATOR_SERVICE) as? Vibrator
                } ?: return
                if (!vibrator.hasVibrator()) return
                vibrator.vibrate(
                    VibrationEffect.createOneShot(40, VibrationEffect.DEFAULT_AMPLITUDE)
                )
            } catch (_: Throwable) {
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        vibrateFeedback(this)   // 先给触觉反馈，再做后面的慢活
        val clickedAt = System.currentTimeMillis()
        var module = intent?.getStringExtra(EXTRA_MODULE).orEmpty()
        var func = intent?.getStringExtra(EXTRA_FUNC).orEmpty()
        val args = intent?.getStringExtra(EXTRA_ARGS).orEmpty().ifBlank { "{}" }
        if (module.isBlank() || func.isBlank()) {
            val fallback = aliasAction(intent?.component?.className ?: "")
            if (fallback != null) {
                module = fallback.first
                func = fallback.second
            }
        }
        val label = resolveLabel(module, func, args)
        finish()
        // 动作要加载 Python、扫蓝牙、等空调回包，界面几秒内不会有任何动静；
        // 300ms 内没人弹过提示就自己补一条“已点击”，让点击先有看得见的反馈。
        announceClicked(label, clickedAt)
        if (module.isBlank() || func.isBlank()) {
            record("error", "缺少 python_module/python_func")
            return
        }
        val appContext = applicationContext
        Thread({
            val raw = try {
                callAction(module, func, appContext, args)
            } catch (error: Throwable) {
                "error: ${error.javaClass.simpleName}: ${error.message}"
            }
            val silent = raw.startsWith(SILENT_PREFIX)
            val detail = if (silent) raw.removePrefix(SILENT_PREFIX) else raw
            record(if (detail.startsWith("error")) "error" else "ok", detail, silent, clickedAt)
        }, "shortcut-action").start()
    }

    /**
     * 调 Python 动作。
     *
     * 冷启动时 Python 是在 Application 的后台协程里引导的（Python.start + app.start），
     * 在 app.start 把 files/site-packages 顶进 sys.path 之前，getModule 会报
     * ModuleNotFoundError；旧实现第一次点击就栽在这里（连“已经开始了”都没有）。
     * 这里只对“模块还没就绪”这一种错误按 200ms 重试，其它异常直接上抛。
     */
    private fun callAction(module: String, func: String, context: Context, args: String): String {
        val deadline = System.currentTimeMillis() + PYTHON_READY_TIMEOUT_MS
        var last: Throwable? = null
        while (System.currentTimeMillis() < deadline) {
            try {
                if (!Python.isStarted()) {
                    last = IllegalStateException("python not started")
                    Thread.sleep(150)
                    continue
                }
                return Python.getInstance()
                    .getModule(module)
                    .callAttr(func, context, args)
                    ?.toString() ?: "null"
            } catch (error: Throwable) {
                last = error
                if (!pythonNotReady(error)) throw error
                android.util.Log.d("ShortcutFeedback", "python not ready: ${error.message}")
                Thread.sleep(200)
            }
        }
        throw last ?: IllegalStateException("python not ready")
    }

    private fun pythonNotReady(error: Throwable): Boolean {
        val message = error.message.orEmpty()
        return message.contains("ModuleNotFoundError") || message.contains("No module named")
    }

    /**
     * 点击后的兑底提示：到点时如果这次点击还没人弹过 Toast，就弹“xxx 已点击”。
     *
     * 目标动作（如空调制热）自己弹的“制热27度”会走同一条 ToastQueue，入队时
     * 立刻刷新时间戳，所以正常情况下不会多出一条。
     */
    private fun announceClicked(label: String, clickedAt: Long) {
        val text = if (label.isBlank()) "已点击，正在执行…" else "$label 已点击"
        try {
            Handler(Looper.getMainLooper()).postDelayed({
                try {
                    val given = ToastQueue.requestedSince(clickedAt)
                    android.util.Log.d(
                        "ShortcutFeedback",
                        (if (given) "skip" else "show") + ": " + text
                    )
                    if (!given) {
                        ToastQueue.show(applicationContext, text)
                    }
                } catch (_: Throwable) {
                }
            }, FEEDBACK_DELAY_MS)
        } catch (_: Throwable) {
        }
    }

    /**
     * 图标标签：新图标会写进 extra；老图标没有 extra 时，按 module/func/args
     * 反查已固定到桌面的快捷方式拿它的 shortLabel（不要求用户重新拖一次图标）。
     */
    private fun resolveLabel(module: String, func: String, args: String): String {
        val direct = intent?.getStringExtra(EXTRA_LABEL).orEmpty().trim()
        if (direct.isNotEmpty()) return direct
        if (module.isBlank() || func.isBlank()) return ""
        return try {
            val manager = getSystemService(ShortcutManager::class.java)
            if (manager == null) {
                android.util.Log.w("ShortcutFeedback", "no ShortcutManager")
                return ""
            }
            val pinned = manager.getShortcuts(ShortcutManager.FLAG_MATCH_PINNED).orEmpty()
            for (info in pinned) {
                val target = info.intent ?: continue
                if (target.component?.className != javaClass.name) continue
                if (target.getStringExtra(EXTRA_MODULE) != module) continue
                if (target.getStringExtra(EXTRA_FUNC) != func) continue
                val pinnedArgs = target.getStringExtra(EXTRA_ARGS).orEmpty().ifBlank { "{}" }
                if (canonicalArgs(pinnedArgs) != canonicalArgs(args)) continue
                return info.shortLabel?.toString().orEmpty()
            }
            android.util.Log.w(
                "ShortcutFeedback",
                "label not matched, pinned=" + pinned.size +
                    ", self=" + javaClass.name + ", module=" + module +
                    ", func=" + func + ", args=" + args
            )
            ""
        } catch (error: Throwable) {
            android.util.Log.w("ShortcutFeedback", "resolve label failed", error)
            ""
        }
    }

    /** JSON 参数比较口径：空白、键顺序不同也算同一个动作。 */
    private fun canonicalArgs(raw: String): String {
        return try {
            val obj = JSONObject(raw.ifBlank { "{}" })
            obj.keys().asSequence().sorted().joinToString(",", "{", "}") { key ->
                key + "=" + obj.opt(key).toString()
            }
        } catch (_: Throwable) {
            raw.trim()
        }
    }

    private fun record(result: String, detail: String, silent: Boolean = false,
                       clickedAt: Long = System.currentTimeMillis()) {
        try {
            RpcUiController.setState(
                "shortcut_action.last_result",
                JSONObject()
                    .put("result", result)
                    .put("detail", detail.take(500))
                    .put("ts", System.currentTimeMillis() / 1000)
                    .toString()
            )
        } catch (_: Throwable) {
        }
        if (silent && result == "ok") return
        // 目标已经自己提示过（“制热27度”/失败原因），就不再补一条“已执行”去抢 Toast 名额
        if (ToastQueue.requestedSince(clickedAt)) return
        val text = if (result == "ok") "已执行" else "执行失败：${detail.take(120)}"
        ToastQueue.show(applicationContext, text)
    }
}
