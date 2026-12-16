package com.kingzcheung.xime.ui.shortcut

import android.app.Activity
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.graphics.Typeface
import android.text.InputType
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import com.chaquo.python.Python
import org.json.JSONObject

/** 关屏 IP 设置页：可手动输入、自动经现有 MQTT 获取 x230 IP、测试连接。 */
class ScreenOffConfigActivity : Activity() {

    companion object {
        const val ACTION_AUTO_IP = "com.qgb.xime.action.SCREEN_OFF_AUTO_IP"
        const val ACTION_MANUAL_IP = "com.qgb.xime.action.SCREEN_OFF_MANUAL_IP"
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private lateinit var ipInput: EditText
    private lateinit var topicInput: EditText
    private lateinit var status: TextView
    private lateinit var autoButton: Button
    private lateinit var codeView: TextView

    private fun py() = Python.getInstance().getModule("feature_shortcut")

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val density = resources.displayMetrics.density
        fun dp(value: Int) = (value * density).toInt()

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(20), dp(20), dp(20))
        }
        val title = TextView(this).apply {
            text = "关屏设置"
            textSize = 20f
        }
        val hintView = TextView(this).apply {
            text = "点击桌面“关屏”图标会访问 http://IP:1122 关闭目标机器屏幕"
            textSize = 13f
        }
        val topicLabel = TextView(this).apply {
            text = "目标 topic"
            textSize = 14f
        }
        topicInput = EditText(this).apply {
            hint = "默认 x230"
            inputType = InputType.TYPE_CLASS_TEXT
            setSingleLine(true)
            setText(callString("get_topic"))
        }
        val ipLabel = TextView(this).apply {
            text = "关屏目标 IP"
            textSize = 14f
        }
        ipInput = EditText(this).apply {
            hint = "例如 192.168.1.2"
            inputType = InputType.TYPE_CLASS_TEXT
            setSingleLine(true)
            setText(callString("get_ip"))
        }
        status = TextView(this).apply {
            text = ""
            textSize = 13f
            setPadding(0, dp(8), 0, dp(8))
        }
        val codeLabel = TextView(this).apply {
            text = "执行代码"
            textSize = 14f
            setPadding(0, dp(12), 0, dp(4))
        }
        codeView = TextView(this).apply {
            text = callCode()
            textSize = 11f
            typeface = Typeface.MONOSPACE
            setTextIsSelectable(true)
            setPadding(dp(10), dp(10), dp(10), dp(10))
            setBackgroundColor(0xFFF1F3F4.toInt())
        }
        autoButton = Button(this).apply { text = "自动获取 IP" }
        val saveButton = Button(this).apply { text = "保存" }
        val testButton = Button(this).apply { text = "测试连接" }
        val buttonRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            addView(autoButton, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(saveButton, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(testButton, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        }
        root.addView(title)
        root.addView(hintView)
        root.addView(topicLabel)
        root.addView(topicInput)
        root.addView(ipLabel)
        root.addView(ipInput)
        root.addView(buttonRow)
        root.addView(status)
        root.addView(codeLabel)
        root.addView(codeView)
        setContentView(ScrollView(this).apply { addView(root) })

        saveButton.setOnClickListener { saveIp() }
        autoButton.setOnClickListener { autoDetectIp() }
        testButton.setOnClickListener { testConnection() }

        when (intent?.action) {
            ACTION_AUTO_IP -> autoDetectIp()
            ACTION_MANUAL_IP -> ipInput.requestFocus()
        }
    }

    private fun callString(method: String): String = try {
        py().callAttr(method, applicationContext).toString()
    } catch (error: Throwable) {
        android.util.Log.e("xime-screen-off", "$method failed", error)
        ""
    }

    /** 取 Python 侧真实执行的代码原文，展示在设置页底部。 */
    private fun callCode(): String = try {
        py().callAttr("code_preview").toString()
    } catch (error: Throwable) {
        android.util.Log.e("xime-screen-off", "code_preview failed", error)
        "code_preview 不可用：" + (error.message ?: error.javaClass.simpleName)
    }

    private fun saveIp() {
        val topic = try {
            py().callAttr("set_topic", applicationContext, topicInput.text.toString().trim()).toString()
        } catch (error: Throwable) {
            "x230"
        }
        val saved = try {
            py().callAttr("set_ip", applicationContext, ipInput.text.toString().trim()).toString()
        } catch (error: Throwable) {
            ""
        }
        if (saved.isEmpty()) {
            status.text = "IP 格式不正确（topic 已保存：$topic）"
            return
        }
        Toast.makeText(this, "已保存：$saved（topic=$topic）", Toast.LENGTH_SHORT).show()
        finish()
    }

    private fun autoDetectIp() {
        autoButton.isEnabled = false
        val topic = try {
            py().callAttr("set_topic", applicationContext, topicInput.text.toString().trim()).toString()
        } catch (error: Throwable) {
            "x230"
        }
        status.text = "正在通过现有 MQTT 连接获取 $topic IP..."
        val ctx = applicationContext
        Thread {
            val text = try {
                py().callAttr("auto_detect_ip_json", ctx).toString()
            } catch (error: Throwable) {
                "{\"ok\":false,\"error\":\"${error.message}\"}"
            }
            mainHandler.post {
                if (isFinishing || isDestroyed) return@post
                autoButton.isEnabled = true
                try {
                    val json = JSONObject(text)
                    if (json.optBoolean("ok")) {
                        val ip = json.optString("ip")
                        val usedTopic = json.optString("topic")
                        ipInput.setText(ip)
                        status.text = "已获取并保存：$ip（topic=$usedTopic）"
                    } else {
                        status.text = "获取失败：${json.optString("error")}"
                    }
                } catch (error: Exception) {
                    status.text = "获取失败：$text"
                }
            }
        }.start()
    }

    private fun testConnection() {
        status.text = "正在测试..."
        val ctx = applicationContext
        Thread {
            val text = try {
                py().callAttr("test_connection_json", ctx).toString()
            } catch (error: Throwable) {
                "{\"ok\":false,\"error\":\"${error.message}\"}"
            }
            mainHandler.post {
                if (isFinishing || isDestroyed) return@post
                try {
                    val json = JSONObject(text)
                    status.text = if (json.optBoolean("ok")) {
                        "连接成功：${json.optString("body")}"
                    } else {
                        "连接失败：${json.optString("error")}"
                    }
                } catch (error: Exception) {
                    status.text = "测试失败：$text"
                }
            }
        }.start()
    }
}
