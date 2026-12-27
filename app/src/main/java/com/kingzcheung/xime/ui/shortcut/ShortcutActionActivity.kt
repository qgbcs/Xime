package com.kingzcheung.xime.ui.shortcut

import android.app.Activity
import android.content.Context
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.widget.Toast
import com.chaquo.python.Python
import com.kingzcheung.xime.util.RpcUiController
import org.json.JSONObject

/**
 * 桌面“动作”快捷方式宿主：无界面、不驻留。
 *
 * extras 约定：
 * - python_module：Python 模块名，如 midea_ui；
 * - python_func：模块函数名，签名 func(applicationContext, argsJson) -> str；
 * - python_args：JSON 字符串，原样交给 Python。
 *
 * 同时承接抽屉 activity-alias 的无 extra 入口：别名组件名映射为默认动作
 * （ScreenOffAlias -> feature_shortcut.run_screen_off_action，
 *   TimeToastAlias -> feature_shortcut.show_time_action）。
 * Python 返回 "silent:xxx" 时视为成功但不额外弹“已执行”Toast，由动作自己负责提示。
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
        private const val SILENT_PREFIX = "silent:"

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
        finish()
        if (module.isBlank() || func.isBlank()) {
            record("error", "缺少 python_module/python_func")
            return
        }
        val appContext = applicationContext
        Thread({
            val raw = try {
                Python.getInstance()
                    .getModule(module)
                    .callAttr(func, appContext, args)
                    ?.toString() ?: "null"
            } catch (error: Throwable) {
                "error: ${error.javaClass.simpleName}: ${error.message}"
            }
            val silent = raw.startsWith(SILENT_PREFIX)
            val detail = if (silent) raw.removePrefix(SILENT_PREFIX) else raw
            record(if (detail.startsWith("error")) "error" else "ok", detail, silent)
        }, "shortcut-action").start()
    }

    private fun record(result: String, detail: String, silent: Boolean = false) {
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
        val text = if (result == "ok") "已执行" else "执行失败：${detail.take(120)}"
        Handler(Looper.getMainLooper()).post {
            try {
                Toast.makeText(applicationContext, text, Toast.LENGTH_SHORT).show()
            } catch (_: Throwable) {
            }
        }
    }
}
