package com.kingzcheung.xime.ui.shortcut

import android.app.Activity
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.widget.Toast
import com.chaquo.python.Python
import com.kingzcheung.xime.util.RpcUiController
import org.json.JSONObject

/**
 * 桌面“动作”快捷方式宿主：无界面、不驻留。
 *
 * extras 约定：
 * - python_module：Python 模块名，如 feature_midea；
 * - python_func：模块函数名，签名 func(applicationContext, argsJson) -> str；
 * - python_args：JSON 字符串，原样交给 Python。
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
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val module = intent?.getStringExtra(EXTRA_MODULE).orEmpty()
        val func = intent?.getStringExtra(EXTRA_FUNC).orEmpty()
        val args = intent?.getStringExtra(EXTRA_ARGS).orEmpty().ifBlank { "{}" }
        finish()
        if (module.isBlank() || func.isBlank()) {
            record("error", "缺少 python_module/python_func")
            return
        }
        val appContext = applicationContext
        Thread({
            val detail = try {
                Python.getInstance()
                    .getModule(module)
                    .callAttr(func, appContext, args)
                    ?.toString() ?: "null"
            } catch (error: Throwable) {
                "error: ${error.javaClass.simpleName}: ${error.message}"
            }
            record(if (detail.startsWith("error")) "error" else "ok", detail)
        }, "shortcut-action").start()
    }

    private fun record(result: String, detail: String) {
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
        val text = if (result == "ok") "已执行" else "执行失败：${detail.take(120)}"
        Handler(Looper.getMainLooper()).post {
            try {
                Toast.makeText(applicationContext, text, Toast.LENGTH_SHORT).show()
            } catch (_: Throwable) {
            }
        }
    }
}
