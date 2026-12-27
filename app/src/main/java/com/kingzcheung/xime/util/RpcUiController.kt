package com.kingzcheung.xime.util
import com.kingzcheung.xime.settings.*

import android.content.Context
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.ShortcutInfo
import android.content.pm.ShortcutManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.drawable.Icon
import android.net.Uri
import android.os.Bundle
import com.chaquo.python.Python
import com.kingzcheung.xime.BuildConfig
import com.kingzcheung.xime.rime.RimeEngine
import com.kingzcheung.xime.settings.SchemaManager
import com.kingzcheung.xime.ui.feedback.FeedbackActivity
import com.kingzcheung.xime.settings.SettingsPreferences
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.RandomAccessFile
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.ArrayDeque
import java.util.Locale
import java.util.TimeZone

object RpcUiController {
    private const val MAX_LOG_CHARS = 100 * 1024
    private const val MAX_LOG_LINES = 1000
    private const val MEMORY_LOG_KEY = "log.memory"
    private const val LOG_HEIGHT_KEY = "log.height.dp"
    private const val LOG_HEIGHT_OVERRIDE_KEY = "log.height.override.dp"
    private const val MAX_IME_UI_TRACE_EVENTS = 300
    private const val SUPPORT_INTENT_KEY = "settings.support_intent"
    private const val SUPPORT_INTENT_PREFS = "rpc_ui_settings"
    private const val SUPPORT_INTENT_PREF_KEY = "support_intent"
    /** 持久化的 UI 覆盖键前缀：ui_override:<target>#<prop>（与设置页快捷入口共用 prefs）。 */
    private const val UI_OVERRIDE_PREF_PREFIX = "ui_override:"
    private val DEFAULT_SUPPORT_INTENT =
        """
{
    "action": "android.intent.action.VIEW",
    "data": "weixin://",
    "package": "com.tencent.mm",
    "title": "有任何问题需要任何帮助请联系我",
    "subtitle": "首选键盘 问题反馈 页面，如果没有得到及时回复，QQ交流群1079966498 微信搜索添加wxsucks"
}
        """.trimIndent()

    data class SupportIntentDisplay(val title: String, val subtitle: String)

    /**
     * 活动 IME 提供的"输入/候选"直达测试桥。
     * 由 XimeInputMethodService 在创建时挂载、销毁时摘除；RPC 据此直接驱动
     * 真实输入管线（设置编码/敲单键/点候选/读状态），无需 adb 模拟点击。
     */
    interface ImeTestBridge {
        /** 设置整段编码（setInput + 走生产映射刷新候选栏），返回状态 JSON。 */
        fun type(code: String): String
        /** 真实敲入一个字符（processKey 单键管线），返回状态 JSON。 */
        fun pressKey(letter: String): String
        /** 点击候选（走 selectCandidateAsync 生产路径），返回前后状态和实际上屏文本。 */
        fun pick(index: Int, expectedCandidate: String?): String
        /** 翻到 Rime 下一页并返回候选状态。 */
        fun pageDown(): String
        /** 翻到 Rime 上一页并返回候选状态。 */
        fun pageUp(): String
        /** 清空组合与候选栏，返回状态 JSON。 */
        fun reset(): String
        /** 只读当前完整输入/候选状态 JSON。 */
        fun snapshot(): String
        /** 只读候选来源、学习频率和首屏显示映射。 */
        fun diagnostics(): String
        /** 只读当前 IME 窗口、编辑器和输入/候选摘要。 */
        fun uiSnapshot(): String
    }

    private var imeBridge: ImeTestBridge? = null
    private val imeUiTrace = ArrayDeque<JSONObject>()
    private val imeUiTraceLock = Any()

    /** Record one bounded UI/IME event together with the state observed at that moment. */
    @JvmStatic
    fun recordImeUiEvent(event: String, state: JSONObject) {
        val entry = JSONObject(state.toString())
            .put("event", event)
            .put("timestamp_ms", System.currentTimeMillis())
            .put("elapsed_realtime_ms", android.os.SystemClock.elapsedRealtime())
        synchronized(imeUiTraceLock) {
            if (imeUiTrace.size >= MAX_IME_UI_TRACE_EVENTS) imeUiTrace.removeFirst()
            imeUiTrace.addLast(entry)
        }
    }

    /** Read the bounded event trace; optionally clear it after taking the snapshot. */
    @JvmStatic
    @JvmOverloads
    fun imeUiTrace(clear: Boolean = false): String {
        synchronized(imeUiTraceLock) {
            val events = JSONArray()
            imeUiTrace.forEach { events.put(JSONObject(it.toString())) }
            if (clear) imeUiTrace.clear()
            return JSONObject()
                .put("ok", true)
                .put("capacity", MAX_IME_UI_TRACE_EVENTS)
                .put("count", events.length())
                .put("events", events)
                .toString()
        }
    }

    /** RPC：合并只读窗口快照与最近 UI 事件，方便一次调用检查焦点与菜单路径。 */
    @JvmStatic
    fun imeUiDiagnostics(): String {
        val bridge = imeBridge ?: return imeUnavailable()
        val snapshot = JSONObject(bridge.uiSnapshot())
        val trace = JSONObject(imeUiTrace())
        val events = trace.optJSONArray("events") ?: JSONArray()
        val recentEvents = JSONArray()
        val first = (events.length() - 50).coerceAtLeast(0)
        for (index in first until events.length()) {
            recentEvents.put(JSONObject(events.getJSONObject(index).toString()))
        }
        return JSONObject()
            .put("ok", true)
            .put("snapshot", snapshot)
            .put(
                "trace",
                JSONObject()
                    .put("capacity", trace.optInt("capacity"))
                    .put("count", trace.optInt("count"))
                    .put("recent_events", recentEvents)
            )
            .toString()
    }

    /** 供活动 IME 挂载/摘除测试桥。 */
    fun attachIme(bridge: ImeTestBridge) { imeBridge = bridge }
    fun detachIme(bridge: ImeTestBridge) { if (imeBridge === bridge) imeBridge = null }

    private var context: Context? = null
    private val _state = MutableStateFlow<Map<String, String>>(emptyMap())
    val state: StateFlow<Map<String, String>> = _state.asStateFlow()

    fun initialize(appContext: Context) {
        context = appContext.applicationContext
        val logHeight = SettingsPreferences.getRpcLogHeightDp(appContext.applicationContext)
        val savedSupportIntent = appContext.applicationContext
            .getSharedPreferences(SUPPORT_INTENT_PREFS, Context.MODE_PRIVATE)
            .getString(SUPPORT_INTENT_PREF_KEY, null)
        _state.update { current ->
            buildMap {
                putAll(current)
                put(LOG_HEIGHT_KEY, logHeight.toString())
                put(MEMORY_LOG_KEY, current[MEMORY_LOG_KEY].orEmpty())
                if (savedSupportIntent != null) put(SUPPORT_INTENT_KEY, savedSupportIntent)
            }
        }
        restoreUiOverrides(appContext.applicationContext)
    }

    private fun uiOverridePrefs(context: Context) =
        context.getSharedPreferences(SUPPORT_INTENT_PREFS, Context.MODE_PRIVATE)

    private fun persistUiOverride(context: Context, target: String, prop: String, value: String): Boolean =
        uiOverridePrefs(context).edit()
            .putString(UI_OVERRIDE_PREF_PREFIX + target + "#" + prop, value)
            .commit()

    private fun removePersistedUiOverride(context: Context, target: String, prop: String): Boolean =
        uiOverridePrefs(context).edit()
            .remove(UI_OVERRIDE_PREF_PREFIX + target + "#" + prop)
            .commit()

    private fun removePersistedUiTarget(context: Context, target: String) {
        val prefs = uiOverridePrefs(context)
        val editor = prefs.edit()
        prefs.all.keys
            .filter { it.startsWith(UI_OVERRIDE_PREF_PREFIX + target + "#") }
            .forEach { editor.remove(it) }
        editor.commit()
    }

    private fun clearPersistedUiOverrides(context: Context) {
        val prefs = uiOverridePrefs(context)
        val editor = prefs.edit()
        prefs.all.keys
            .filter { it.startsWith(UI_OVERRIDE_PREF_PREFIX) }
            .forEach { editor.remove(it) }
        editor.commit()
    }

    /** 启动时回放持久化覆盖：逐条按白名单与值校验，坏数据直接丢弃；异常只降级不阻塞启动。 */
    private fun restoreUiOverrides(appContext: Context) {
        try {
            uiOverridePrefs(appContext).all.forEach { (prefKey, rawValue) ->
                if (!prefKey.startsWith(UI_OVERRIDE_PREF_PREFIX)) return@forEach
                val value = rawValue as? String ?: return@forEach
                val composite = prefKey.removePrefix(UI_OVERRIDE_PREF_PREFIX)
                val index = composite.lastIndexOf('#')
                if (index <= 0) return@forEach
                val target = composite.substring(0, index)
                val prop = composite.substring(index + 1)
                if (prop !in (UI_TARGET_PROPS[target] ?: return@forEach)) return@forEach
                if (validateUiValue(prop, value) != null) return@forEach
                UiOverrides.set(target, prop, value)
            }
        } catch (error: Throwable) {
            // 边缘功能：持久化恢复失败只降级
        }
    }

    @JvmStatic
    fun setState(key: String, value: String) {
        require(key.isNotBlank()) { "UI state key must not be blank" }
        if (key == LOG_HEIGHT_KEY) {
            val heightDp = value.toFloatOrNull()
                ?: throw IllegalArgumentException("RPC log height must be numeric")
            require(heightDp.isFinite() && heightDp >= 0f) {
                "RPC log height must be a finite non-negative value"
            }
            val boundedHeight = heightDp.coerceAtMost(1000f)
            val appContext = checkNotNull(context) { "controller_not_initialized" }
            SettingsPreferences.setRpcLogHeightDp(appContext, boundedHeight)
            _state.update {
                (it + (LOG_HEIGHT_KEY to boundedHeight.toString())) - LOG_HEIGHT_OVERRIDE_KEY
            }
        } else {
            _state.update { it + (key to value) }
        }
    }

    @JvmStatic
    fun appendLog(message: String) {
        if (message.isBlank()) return
        _state.update { current ->
            val previous = current[MEMORY_LOG_KEY].orEmpty()
            val combined = (previous + message)
            val lines = combined.split('\n')
            val trimmed = if (lines.size > MAX_LOG_LINES) {
                lines.takeLast(MAX_LOG_LINES)
            } else {
                lines
            }.joinToString("\n")
            val bounded = if (trimmed.length > MAX_LOG_CHARS) trimmed.takeLast(MAX_LOG_CHARS) else trimmed
            current + (MEMORY_LOG_KEY to bounded)
        }
    }

    @JvmStatic
    fun clearLog() {
        _state.update { it + (MEMORY_LOG_KEY to "") }
    }

    @JvmStatic
    fun removeState(key: String) {
        _state.update { it - key }
    }

    @JvmStatic
    fun getState(key: String): String? = _state.value[key]

    @JvmStatic
    fun supportIntentDisplay(configJson: String?): SupportIntentDisplay {
        val config = JSONObject(configJson ?: DEFAULT_SUPPORT_INTENT)
        val hasCustomConfig = configJson != null
        val title = config.optString("title").takeIf { it.isNotBlank() }
            ?: if (hasCustomConfig) "快捷入口" else "拨打客服电话"
        val subtitle = config.optString("subtitle").takeIf { it.isNotBlank() }
            ?: config.optString("data").takeIf { it.isNotBlank() }
            ?: config.optString("action").takeIf { it.isNotBlank() }
            ?: if (hasCustomConfig) "说明" else "10086"
        return SupportIntentDisplay(title, subtitle)
    }

    /** RPC：保存设置页快捷入口的 Intent 配置，后续点击入口时使用。 */
    @JvmStatic
    fun setSupportIntent(configJson: String): String {
        val config = try {
            JSONObject(configJson)
        } catch (error: org.json.JSONException) {
            return errorResult("invalid_intent_config:${error.message}")
        }
        val action = config.optString("action").takeIf { it.isNotBlank() }
        val component = config.optString("component").takeIf {
            config.has("component") && !config.isNull("component") && it.isNotBlank()
        }
        if (action == null && component == null) {
            return errorResult("intent_action_or_component_required")
        }

        val appContext = context ?: return errorResult("controller_not_initialized")
        val saved = appContext.getSharedPreferences(SUPPORT_INTENT_PREFS, Context.MODE_PRIVATE)
            .edit()
            .putString(SUPPORT_INTENT_PREF_KEY, config.toString())
            .commit()
        if (!saved) return errorResult("support_intent_save_failed")
        _state.update { it + (SUPPORT_INTENT_KEY to config.toString()) }
        return JSONObject().put("ok", true).put("saved", true).toString()
    }

    /** RPC：清除自定义入口配置并恢复默认拨号 10086。 */
    @JvmStatic
    fun clearSupportIntent(): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        val cleared = appContext.getSharedPreferences(SUPPORT_INTENT_PREFS, Context.MODE_PRIVATE)
            .edit()
            .remove(SUPPORT_INTENT_PREF_KEY)
            .commit()
        if (!cleared) return errorResult("support_intent_clear_failed")
        _state.update { it - SUPPORT_INTENT_KEY }
        return JSONObject().put("ok", true).put("saved", true).toString()
    }

    /** 设置页快捷入口点击时调用；未自定义时默认打开拨号盘并填入 10086。 */
    @JvmStatic
    fun launchSupportIntent(): String =
        startIntent(_state.value[SUPPORT_INTENT_KEY] ?: DEFAULT_SUPPORT_INTENT)

    /**
     * RPC：从 JSON 配置启动 Intent，支持 action、data、type、package、component、
     * categories、flags、chooser 和基本类型 extras。
     * 例如：startIntent('{"action":"android.intent.action.DIAL","data":"tel:10086"}')
     */
    @JvmStatic
    fun startIntent(configJson: String): String {
        val (intent, useChooser, chooserTitle) = try {
            val config = JSONObject(configJson)
            val action = config.optString("action").takeIf { it.isNotBlank() }
            val componentName = config.optString("component").takeIf {
                config.has("component") && !config.isNull("component") && it.isNotBlank()
            }
            if (action == null && componentName == null) {
                return errorResult("intent_action_or_component_required")
            }

            val intent = Intent(action).apply {
                config.optString("data").takeIf {
                    config.has("data") && !config.isNull("data") && it.isNotBlank()
                }?.let { data ->
                    val mimeType = config.optString("type").takeIf {
                        config.has("type") && !config.isNull("type") && it.isNotBlank()
                    }
                    if (mimeType == null) setData(Uri.parse(data))
                    else setDataAndType(Uri.parse(data), mimeType)
                } ?: config.optString("type").takeIf {
                    config.has("type") && !config.isNull("type") && it.isNotBlank()
                }?.let { type -> setType(type) }

                config.optString("package").takeIf {
                    config.has("package") && !config.isNull("package") && it.isNotBlank()
                }?.let(::setPackage)
                componentName?.let { flattened ->
                    val component = android.content.ComponentName.unflattenFromString(flattened)
                        ?: return errorResult("invalid_intent_component")
                    setComponent(component)
                }
                config.optJSONArray("categories")?.let { categories ->
                    for (index in 0 until categories.length()) {
                        val category = categories.optString(index).takeIf(String::isNotBlank)
                            ?: return errorResult("invalid_intent_category")
                        addCategory(category)
                    }
                }
                if (config.has("flags") && !config.isNull("flags")) {
                    val flags = config.opt("flags") as? Number
                        ?: return errorResult("invalid_intent_flags")
                    if (flags.toLong() !in Int.MIN_VALUE.toLong()..Int.MAX_VALUE.toLong()) {
                        return errorResult("invalid_intent_flags")
                    }
                    addFlags(flags.toInt())
                }
                config.optJSONObject("extras")?.let { extras ->
                    val keys = extras.keys()
                    while (keys.hasNext()) {
                        val key = keys.next()
                        putRpcIntentExtra(this, key, extras.get(key))
                    }
                }
            }
            Triple(
                intent,
                config.optBoolean("chooser", false),
                config.optString("chooser_title").takeIf {
                    config.has("chooser_title") && !config.isNull("chooser_title")
                }
            )
        } catch (error: org.json.JSONException) {
            return errorResult("invalid_intent_config:${error.message}")
        } catch (error: IllegalArgumentException) {
            return errorResult("invalid_intent_config:${error.message}")
        }

        return try {
            val appContext = context ?: return errorResult("controller_not_initialized")
            val launchIntent = if (useChooser) {
                Intent.createChooser(intent, chooserTitle)
            } else {
                intent
            }
            launchIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            appContext.startActivity(launchIntent)
            JSONObject().put("ok", true).put("action", intent.action).toString()
        } catch (error: ActivityNotFoundException) {
            errorResult("intent_activity_not_found:${error.message}")
        } catch (error: SecurityException) {
            errorResult("intent_not_allowed:${error.message}")
        }
    }

    private fun putRpcIntentExtra(intent: Intent, key: String, value: Any) {
        when (value) {
            is String -> intent.putExtra(key, value)
            is Boolean -> intent.putExtra(key, value)
            is Int -> intent.putExtra(key, value)
            is Long -> intent.putExtra(key, value)
            is Double -> intent.putExtra(key, value)
            is JSONObject -> intent.putExtra(key, value.toRpcBundle())
            is JSONArray -> when {
                (0 until value.length()).all { value.opt(it) is String } ->
                    intent.putExtra(key, Array(value.length()) { value.getString(it) })
                (0 until value.length()).all { value.opt(it) is Boolean } ->
                    intent.putExtra(key, BooleanArray(value.length()) { value.getBoolean(it) })
                (0 until value.length()).all { value.opt(it) is Int } ->
                    intent.putExtra(key, IntArray(value.length()) { value.getInt(it) })
                (0 until value.length()).all { value.opt(it) is Number } ->
                    intent.putExtra(key, DoubleArray(value.length()) { value.getDouble(it) })
                else -> throw IllegalArgumentException("unsupported_extra_array:$key")
            }
            else -> throw IllegalArgumentException("unsupported_extra_type:$key")
        }
    }

    private fun JSONObject.toRpcBundle(): Bundle = Bundle().also { bundle ->
        val keys = keys()
        while (keys.hasNext()) {
            val key = keys.next()
            when (val value = get(key)) {
                is String -> bundle.putString(key, value)
                is Boolean -> bundle.putBoolean(key, value)
                is Int -> bundle.putInt(key, value)
                is Long -> bundle.putLong(key, value)
                is Double -> bundle.putDouble(key, value)
                is JSONObject -> bundle.putBundle(key, value.toRpcBundle())
                else -> throw IllegalArgumentException("unsupported_bundle_extra:$key")
            }
        }
    }

    /** APK 签名块内自定义构建时间戳 pair 的 ID（未知 ID，验证器忽略）。 */
    private const val SIGNING_BLOCK_TIME_ID = 0x51474254L
    private const val SIGNING_BLOCK_GIT_ID = 0x51474247L
    private val APK_SIG_BLOCK_MAGIC = "APK Sig Block 42".toByteArray(Charsets.US_ASCII)

    /** 构建时刻/commit 写在 APK 签名块内的自定义 pair（各固定 48 字节）。
     *  运行时解析 EOCD→定位签名块→扫描 pair 读取；读不到（旧包或异常）
     *  返回 unknown，不影响 buildInfo 其它字段。
     */
    private fun readSigningBlockPair(targetId: Long, ctx: Context? = context): String {
        return try {
            val apkPath = ctx?.applicationInfo?.sourceDir ?: return "unknown"
            RandomAccessFile(apkPath, "r").use { raf ->
                val fileLen = raf.length()
                if (fileLen < 32) return "unknown"
                // EOCD 位于文件尾 22 + 最大注释(0xFFFF) 范围内
                val scanLen = minOf(fileLen, 22L + 0xFFFF).toInt()
                val tail = ByteArray(scanLen)
                raf.seek(fileLen - scanLen)
                raf.readFully(tail)
                val eocd = findEocd(tail) ?: return "unknown"
                // 中央目录偏移即签名块结尾
                val cdOffset = readU32LE(tail, eocd + 16)
                if (cdOffset < 32L || cdOffset > fileLen) return "unknown"
                // 签名块尾部：size(8) + magic(16)
                val footer = ByteArray(24)
                raf.seek(cdOffset - 24)
                raf.readFully(footer)
                if (!footer.copyOfRange(8, 24).contentEquals(APK_SIG_BLOCK_MAGIC)) {
                    return "unknown"
                }
                val size = readU64LE(footer, 0) // pairs 区长度 + 24
                val pairsLen = size - 24L
                if (pairsLen < 0 || pairsLen > cdOffset - 32L) return "unknown"
                val pairs = ByteArray(pairsLen.toInt())
                raf.seek(cdOffset - size) // 块首为 size(8)，pairs 紧随其后
                raf.readFully(pairs)
                var p = 0
                while (p + 12 <= pairs.size) {
                    val pairLen = readU64LE(pairs, p)
                    val id = readU32LE(pairs, p + 8)
                    if (pairLen < 4L || pairLen - 4L > (pairs.size - p - 12).toLong()) {
                        return "unknown"
                    }
                    if (id == targetId) {
                        val valueLen = (pairLen - 4L).toInt()
                        return String(pairs, p + 12, valueLen, Charsets.UTF_8)
                            .trim().ifEmpty { "unknown" }
                    }
                    p += 8 + pairLen.toInt()
                }
                "unknown"
            }
        } catch (e: Exception) {
            "unknown"
        }
    }

    /** 从尾部缓冲区查找 ZIP EOCD（PK\x05\x06）。 */
    /** 构建 commit：写在签名块，不参与 v2/v3 摘要，也不进 dex。 */
    @JvmStatic
    fun gitHash(ctx: Context?): String = readSigningBlockPair(SIGNING_BLOCK_GIT_ID, ctx)

    private fun findEocd(buf: ByteArray): Int? {
        for (i in buf.size - 22 downTo 0) {
            if (buf[i] == 0x50.toByte() && buf[i + 1] == 0x4B.toByte() &&
                buf[i + 2] == 0x05.toByte() && buf[i + 3] == 0x06.toByte()
            ) {
                return i
            }
        }
        return null
    }

    private fun readU32LE(buf: ByteArray, off: Int): Long {
        return (buf[off].toLong() and 0xFF) or
            ((buf[off + 1].toLong() and 0xFF) shl 8) or
            ((buf[off + 2].toLong() and 0xFF) shl 16) or
            ((buf[off + 3].toLong() and 0xFF) shl 24)
    }

    private fun readU64LE(buf: ByteArray, off: Int): Long {
        return readU32LE(buf, off) or (readU32LE(buf, off + 4) shl 32)
    }

    /** APK 文件 SHA-256（构建产物指纹）。首次调用后缓存，失败返回 unknown。 */
    @Volatile
    private var apkSha256Cache: String? = null

    private fun apkSha256(): String {
        apkSha256Cache?.let { return it }
        val value = try {
            val apkPath = context?.applicationInfo?.sourceDir ?: return "unknown"
            val md = MessageDigest.getInstance("SHA-256")
            File(apkPath).inputStream().use { input ->
                val buf = ByteArray(1 shl 16)
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    md.update(buf, 0, n)
                }
            }
            md.digest().joinToString("") { "%02x".format(it) }
        } catch (e: Exception) {
            "unknown"
        }
        apkSha256Cache = value
        return value
    }

    /** 构建期 BUILD_TIME 只含构建机本地时间与时区偏移（yyyy-MM-dd HH:mm:ss Z）。
     *  读取时再换算成北京时间，拼在原文后的括号里；解析失败原样返回，
     *  保证 buildInfo 基础字段永远可用。
     */
    private fun buildTimeWithBeijing(raw: String): String {
        return try {
            val parser = SimpleDateFormat("yyyy-MM-dd HH:mm:ss Z", Locale.US).apply {
                isLenient = false
            }
            val instant = parser.parse(raw) ?: return raw
            val beijing = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).apply {
                timeZone = TimeZone.getTimeZone("Asia/Shanghai")
            }.format(instant)
            "$raw（北京时间 $beijing）"
        } catch (e: Exception) {
            raw
        }
    }

    /** RPC：构建信息；在基础字段上合并 Python 侧内置模块与 site-packages 摘要。
     *  Python 未启动或 build_extra 失败时只附 python_error，绝不影响基础字段返回。
     *  sitePackages=false（默认）不扫描 site-packages，只返回内置模块汇总。
     *  gitSubmodules=false（默认）不返回 submodule 表；为 true 时附带 git_submodules（path -> commit）。
     */
    @JvmStatic
    @JvmOverloads
    fun buildInfo(sitePackages: Boolean = false, gitSubmodules: Boolean = false): String {
        val info = JSONObject()
            .put("version_name", BuildConfig.VERSION_NAME)
            .put("version_code", BuildConfig.VERSION_CODE)
            .put("git_hash", gitHash(context))
            .put("source_fingerprint", BuildConfig.SOURCE_FINGERPRINT)
            .put("build_time", buildTimeWithBeijing(readSigningBlockPair(SIGNING_BLOCK_TIME_ID)))
            .put("apk_sha256", apkSha256())
        // 递归 submodule commit 表（构建期固化）。默认不返回，需显式传 gitSubmodules=True。
        if (gitSubmodules) {
            info.put("git_submodules", try {
                JSONObject(BuildConfig.GIT_SUBMODULES)
            } catch (e: Exception) {
                JSONObject()
            })
        }
        try {
            if (Python.isStarted()) {
                val extra = JSONObject(
                    Python.getInstance()
                        .getModule("app")
                        .callAttr("build_extra", sitePackages)
                        .toString()
                )
                for (key in extra.keys()) {
                    info.put(key, extra.get(key))
                }
            }
        } catch (e: Throwable) {
            info.put("python_error", e.message ?: e.javaClass.simpleName)
        }
        return info.toString()
    }

    @JvmStatic
    fun clearState() {
        val logHeight = context?.let(SettingsPreferences::getRpcLogHeightDp)
        _state.value = buildMap {
            put(MEMORY_LOG_KEY, "")
            if (logHeight != null) put(LOG_HEIGHT_KEY, logHeight.toString())
        }
    }

    // ── RPC 通用 UI 覆盖：target#prop -> value，Compose 侧读快照状态自动重组 ──
    private val UI_TARGET_PROPS = mapOf(
        UiOverrides.TARGET_CANDIDATE_LOGO to setOf("badge", "tint"),
        UiOverrides.TARGET_MENU_FEEDBACK to setOf("badge", "label", "icon", "visible"),
        UiOverrides.TARGET_CLIPBOARD_CLEAR_ALL to setOf("visible"),
        UiOverrides.TARGET_MENU_ITEMS to setOf("json"),
    )

    /** 剪贴板「清空」按钮显隐需要跨进程重启保留，同步写入正式设置。 */
    private fun persistClipboardClearAllVisible(visible: Boolean) {
        context?.let { SettingsPreferences.setClipboardClearAllVisible(it, visible) }
    }

    /**
     * RPC：向指定 UI 槽位下发属性，如 RpcUiController.uiSet('ime.menu.feedback','label','问题反馈')。
     * persist 默认 true：同时写入 SharedPreferences，进程重启后由 initialize() 回放；
     * 只需本次进程生效时传 False；持久化失败只降级为内存生效（persisted=false），绝不报错。
     */
    @JvmStatic
    @JvmOverloads
    fun uiSet(target: String, prop: String, value: String, persist: Boolean = true): String {
        val allowed = UI_TARGET_PROPS[target] ?: return errorResult("unknown_target:$target")
        if (prop !in allowed) return errorResult("unknown_prop:$target#$prop")
        validateUiValue(prop, value)?.let { return errorResult(it) }
        UiOverrides.set(target, prop, value)
        if (target == UiOverrides.TARGET_CLIPBOARD_CLEAR_ALL && prop == "visible") {
            persistClipboardClearAllVisible(value != "false")
        }
        if (prop == "badge") {
            // 红点链路：候选栏图标与菜单反馈项共享同一枚角标
            if (target == UiOverrides.TARGET_CANDIDATE_LOGO) {
                UiOverrides.set(UiOverrides.TARGET_MENU_FEEDBACK, "badge", value)
            } else if (target == UiOverrides.TARGET_MENU_FEEDBACK) {
                UiOverrides.set(UiOverrides.TARGET_CANDIDATE_LOGO, "badge", value)
            }
        }
        var persisted = false
        var persistError: String? = null
        if (persist) {
            val appContext = context
            if (appContext == null) {
                persistError = "controller_not_initialized"
            } else if (persistUiOverride(appContext, target, prop, value)) {
                persisted = true
            } else {
                persistError = "persist_failed"
            }
        }
        val result = JSONObject()
            .put("ok", true)
            .put("target", target)
            .put("prop", prop)
            .put("value", value)
            .put("persisted", persisted)
        if (persistError != null) result.put("persist_error", persistError)
        return result.toString()
    }

    /** RPC：清除单个 UI 覆盖属性（内存 + 持久化），恢复默认表现。 */
    @JvmStatic
    fun uiClear(target: String, prop: String): String {
        UiOverrides.clear(target, prop)
        context?.let { removePersistedUiOverride(it, target, prop) }
        if (target == UiOverrides.TARGET_CLIPBOARD_CLEAR_ALL && prop == "visible") {
            persistClipboardClearAllVisible(true)
        }
        if (prop == "badge") UiOverrides.clearBadgeChain()
        return JSONObject().put("ok", true).put("target", target).put("prop", prop).toString()
    }

    /** RPC：清除某个 UI 槽位的全部覆盖属性（内存 + 持久化）。 */
    @JvmStatic
    fun uiClearTarget(target: String): String {
        UiOverrides.clearTarget(target)
        context?.let { removePersistedUiTarget(it, target) }
        if (target == UiOverrides.TARGET_CLIPBOARD_CLEAR_ALL) {
            persistClipboardClearAllVisible(true)
        }
        if (target == UiOverrides.TARGET_CANDIDATE_LOGO || target == UiOverrides.TARGET_MENU_FEEDBACK) {
            UiOverrides.clearBadgeChain()
        }
        return JSONObject().put("ok", true).put("target", target).toString()
    }

    /** RPC：清除所有 UI 覆盖（内存 + 持久化）。 */
    @JvmStatic
    fun uiClearAll(): String {
        UiOverrides.clearAll()
        context?.let { clearPersistedUiOverrides(it) }
        persistClipboardClearAllVisible(true)
        return JSONObject().put("ok", true).toString()
    }

    /** RPC：查询当前生效的 UI 覆盖；persisted 列出跨重启仍会回放的 target#prop。 */
    @JvmStatic
    fun uiList(): String {
        val targets = JSONObject()
        val persisted = JSONArray()
        val persistedKeys = context?.let { prefs ->
            uiOverridePrefs(prefs).all.keys
                .filter { it.startsWith(UI_OVERRIDE_PREF_PREFIX) }
                .map { it.removePrefix(UI_OVERRIDE_PREF_PREFIX) }
                .toSet()
        }.orEmpty()
        UiOverrides.snapshot().forEach { (composite, value) ->
            val index = composite.lastIndexOf('#')
            if (index <= 0) return@forEach
            val target = composite.substring(0, index)
            val prop = composite.substring(index + 1)
            val node = targets.optJSONObject(target) ?: JSONObject().also { targets.put(target, it) }
            node.put(prop, value)
            if (composite in persistedKeys) persisted.put(composite)
        }
        return JSONObject()
            .put("ok", true)
            .put("targets", targets)
            .put("persisted", persisted)
            .toString()
    }

    /** RPC：打开独立的 Python 自绘反馈页面。 */
    @JvmStatic
    fun openFeedback(): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        return try {
            FeedbackActivity.start(appContext)
            JSONObject().put("ok", true).toString()
        } catch (error: Throwable) {
            errorResult("open_feedback_failed:${error.message}")
        }
    }

    /**
     * RPC：模拟"反馈作者"向本机反馈聊天框推送一条消息。
     * 只写入本机聊天记录（页面打开时实时追加气泡），不联网发送。
     */
    @JvmOverloads
    @JvmStatic
    fun feedbackPush(text: String, sender: String = "author"): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        return try {
            Python.getInstance()
                .getModule("feature_feedback")
                .callAttr("push_message", appContext, sender, text)
                .toString()
        } catch (error: Throwable) {
            errorResult("feedback_push_failed:${error.message}")
        }
    }

    /**
     * RPC：立即发布一次 ime_feedback 反馈信号（只发发送事实，不含消息正文）。
     * 成功口径是 QoS1 收到 PUBACK，返回 queued/acked/sent 等字段。
     */
    @JvmStatic
    fun feedbackSignalNow(): String {
        return try {
            Python.getInstance()
                .getModule("feature_feedback")
                .callAttr("publish_signal_now")
                .toString()
        } catch (error: Throwable) {
            errorResult("feedback_signal_failed:${error.message}")
        }
    }

    /** RPC：查看反馈信号状态：MQTT 在线数、待补发消息 id、重试任务概况。 */
    @JvmStatic
    fun feedbackSignalStatus(): String {
        return try {
            Python.getInstance()
                .getModule("feature_feedback")
                .callAttr("signal_status")
                .toString()
        } catch (error: Throwable) {
            errorResult("feedback_signal_status_failed:${error.message}")
        }
    }

    /** RPC：读取本机保存的反馈聊天消息，不发送到任何服务器。 */
    @JvmStatic
    fun feedbackMessages(): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        val file = File(File(appContext.filesDir, "feedback"), "messages.json")
        val messages = try {
            if (file.exists()) JSONArray(file.readText(Charsets.UTF_8)) else JSONArray()
        } catch (error: Throwable) {
            return errorResult("feedback_read_failed:${error.message}")
        }
        return JSONObject()
            .put("ok", true)
            .put("count", messages.length())
            .put("messages", messages)
            .toString()
    }

    private fun validateUiValue(prop: String, value: String): String? = when (prop) {
        "badge" -> if (value.isBlank()) {
            "badge_empty"
        } else {
            try {
                JSONObject(value)
                null
            } catch (e: org.json.JSONException) {
                "badge_invalid_json"
            }
        }
        "visible" -> if (value == "true" || value == "false") null else "visible_must_be_true_or_false"
        "json" -> try {
            JSONArray(value)
            null
        } catch (e: org.json.JSONException) {
            "json_invalid_array"
        }
        "tint" -> try {
            android.graphics.Color.parseColor(value)
            null
        } catch (e: IllegalArgumentException) {
            "tint_invalid_color"
        }
        else -> null
    }

    /** RPC：控制设置页条目显隐；默认隐藏项见 [com.kingzcheung.xime.settings.SettingItems.hiddenByDefault]。 */
    @JvmStatic
    fun setSettingItemVisible(itemId: String, visible: Boolean) {
        val appContext = checkNotNull(context) { "controller_not_initialized" }
        SettingsPreferences.setSettingItemVisible(appContext, itemId, visible)
        setState("settings.item.$itemId.visible", visible.toString())
    }

    /** RPC：查询设置页条目是否显示；默认隐藏项见 [com.kingzcheung.xime.settings.SettingItems.hiddenByDefault]。 */
    @JvmStatic
    fun isSettingItemVisible(itemId: String): Boolean {
        val appContext = checkNotNull(context) { "controller_not_initialized" }
        return SettingsPreferences.isSettingItemVisible(appContext, itemId)
    }

    @JvmStatic
    fun listSchemas(): String {
        val appContext = context ?: return JSONObject().put("error", "controller_not_initialized").toString()
        val enabled = SchemaManager.getEnabledSchemas(appContext).toSet()
        val current = SettingsPreferences.getCurrentSchema(appContext)
        val schemas = JSONArray()
        SchemaManager.discoverSchemas(appContext).forEach { schema ->
            schemas.put(JSONObject()
                .put("id", schema.schemaId)
                .put("name", schema.name)
                .put("version", schema.version)
                .put("author", schema.author)
                .put("description", schema.description)
                .put("enabled", schema.schemaId in enabled)
                .put("current", schema.schemaId == current))
        }
        return JSONObject()
            .put("current", current)
            .put("enabled", JSONArray(enabled.toList()))
            .put("schemas", schemas)
            .toString()
    }

    @JvmStatic
    fun setOnlySchema(schemaId: String): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        val schema = SchemaManager.discoverSchemas(appContext)
            .firstOrNull { it.schemaId == schemaId }
            ?: return errorResult("schema_not_found:$schemaId")

        SchemaManager.setEnabledSchemas(appContext, listOf(schema.schemaId))
        SettingsPreferences.setCurrentSchema(appContext, schema.schemaId)

        val rime = if (RimeEngine.isInitialized()) RimeEngine.getInstance() else null
        val switched = rime?.let { engine ->
            schema.schemaId in engine.getAvailableSchemas() && engine.switchSchema(schema.schemaId)
        } ?: false

        return JSONObject()
            .put("ok", true)
            .put("id", schema.schemaId)
            .put("name", schema.name)
            .put("switched", switched)
            .put("requires_deploy", !switched)
            .toString()
    }

    @JvmStatic
    fun listUserDicts(): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        val names = File(appContext.filesDir, "rime")
            .listFiles { file -> file.exists() && file.name.endsWith(".userdb") }
            ?.map { it.name.removeSuffix(".userdb") }
            ?.sorted()
            ?: emptyList()
        return JSONObject()
            .put("ok", true)
            .put("dicts", JSONArray(names))
            .toString()
    }

    @JvmStatic
    fun readUserDict(dictName: String): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        if (!RimeEngine.isInitialized()) return errorResult("rime_not_initialized")
        if (!dictName.matches(Regex("[A-Za-z0-9_.-]+"))) {
            return errorResult("invalid_dict_name")
        }

        val rimeDir = File(appContext.filesDir, "rime")
        val source = File(rimeDir, "$dictName.userdb")
        if (!source.exists()) return errorResult("user_dict_not_found:$dictName")

        val exported = File.createTempFile("rpc-$dictName-", ".userdb.txt", appContext.cacheDir)
        return try {
            val count = RimeEngine.getInstance().exportUserDict(dictName, exported.absolutePath)
            if (count < 0 || !exported.isFile) return errorResult("user_dict_export_failed:$dictName")
            JSONObject()
                .put("ok", true)
                .put("dict", dictName)
                .put("count", count)
                .put("tsv", exported.readText(Charsets.UTF_8))
                .toString()
        } finally {
            exported.delete()
        }
    }

    @JvmStatic
    fun readAllUserDicts(): String {
        val listed = JSONObject(listUserDicts())
        if (!listed.optBoolean("ok", false)) return listed.toString()
        val result = JSONArray()
        val dicts = listed.optJSONArray("dicts") ?: JSONArray()
        for (index in 0 until dicts.length()) {
            result.put(JSONObject(readUserDict(dicts.getString(index))))
        }
        return JSONObject()
            .put("ok", true)
            .put("dicts", result)
            .toString()
    }

    /** 将外部备份的原始 .userdb 文件恢复到 Rime 用户词典目录。重启 Rime 后生效。 */
    @JvmStatic
    fun importUserDict(dictName: String, backupPath: String): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        if (!dictName.matches(Regex("[A-Za-z0-9_.-]+"))) {
            return errorResult("invalid_dict_name")
        }
        val source = File(backupPath)
        if (!source.isFile) return errorResult("backup_not_found:$backupPath")
        if (source.length() == 0L) return errorResult("backup_empty:$dictName")

        return try {
            val targetDir = File(appContext.filesDir, "rime")
            if (!targetDir.exists() && !targetDir.mkdirs()) {
                return errorResult("rime_dir_create_failed")
            }
            val target = File(targetDir, "$dictName.userdb")
            source.copyTo(target, overwrite = true)
            JSONObject()
                .put("ok", true)
                .put("dict", dictName)
                .put("path", target.absolutePath)
                .put("bytes", target.length())
                .put("restart_required", true)
                .toString()
        } catch (error: Exception) {
            errorResult("user_dict_import_failed:${error.message}")
        }
    }

    /**
     * RPC：请求把“点击后 Toast 当前时间”的快捷方式固定到桌面。
     * iconPath 传设备上的 PNG/JPG 绝对路径；为空或解码失败时用内置时钟图标。
     * Android 8+ 由系统弹一次“添加到主屏幕”确认，requested=true 表示请求已发出。
     */
    @JvmStatic
    @JvmOverloads
    fun createShortcut(label: String = "当前时间", iconPath: String? = null): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.O) {
            return errorResult("shortcut_requires_android_8")
        }
        val title = label.trim().ifBlank { "当前时间" }
        val target = actionIntent(appContext, "feature_shortcut", "show_time_action")
        val customBitmap = iconPath?.takeIf { it.isNotBlank() }
            ?.let { path -> runCatching { BitmapFactory.decodeFile(path) }.getOrNull() }
        val iconBitmap = customBitmap ?: buildClockIcon()
        return try {
            val manager = appContext.getSystemService(ShortcutManager::class.java)
                ?: return errorResult("shortcut_manager_unavailable")
            if (!manager.isRequestPinShortcutSupported) {
                return errorResult("pin_shortcut_not_supported")
            }
            val shortcutId = "xime_time_toast_" + System.currentTimeMillis()
            val shortcut = ShortcutInfo.Builder(appContext, shortcutId)
                .setShortLabel(title)
                .setLongLabel(title)
                .setIcon(Icon.createWithBitmap(iconBitmap))
                .setIntent(target)
                .build()
            val requested = manager.requestPinShortcut(shortcut, null)
            JSONObject()
                .put("ok", requested)
                .put("requested", requested)
                .put("id", shortcutId)
                .put("label", title)
                .put("icon", if (customBitmap != null) "custom" else "generated_clock")
                .put("need_confirm", true)
                .toString()
        } catch (error: Exception) {
            errorResult("create_shortcut_failed:" + (error.message ?: error.javaClass.simpleName))
        }
    }

    /**
     * RPC：请求把“关屏”快捷方式固定到桌面。
     * iconPath 为空时使用内置 ic_screen_off 图标。
     */
    @JvmStatic
    @JvmOverloads
    fun createScreenOffShortcut(label: String = "关屏", iconPath: String? = null): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.O) {
            return errorResult("shortcut_requires_android_8")
        }
        val title = label.trim().ifBlank { "关屏" }
        val target = actionIntent(appContext, "feature_shortcut", "run_screen_off_action")
        val customBitmap = iconPath?.takeIf { it.isNotBlank() }
            ?.let { path -> runCatching { BitmapFactory.decodeFile(path) }.getOrNull() }
        val icon = if (customBitmap != null) {
            Icon.createWithBitmap(customBitmap)
        } else {
            Icon.createWithResource(appContext.packageName, com.kingzcheung.xime.R.drawable.ic_screen_off)
        }
        return try {
            val manager = appContext.getSystemService(ShortcutManager::class.java)
                ?: return errorResult("shortcut_manager_unavailable")
            if (!manager.isRequestPinShortcutSupported) {
                return errorResult("pin_shortcut_not_supported")
            }
            val shortcutId = "xime_screen_off_" + System.currentTimeMillis()
            val shortcut = ShortcutInfo.Builder(appContext, shortcutId)
                .setShortLabel(title)
                .setLongLabel(title)
                .setIcon(icon)
                .setIntent(target)
                .build()
            val requested = manager.requestPinShortcut(shortcut, null)
            JSONObject()
                .put("ok", requested)
                .put("requested", requested)
                .put("id", shortcutId)
                .put("label", title)
                .put("icon", if (customBitmap != null) "custom" else "screen_off")
                .put("need_confirm", true)
                .toString()
        } catch (error: Exception) {
            errorResult("create_screen_off_shortcut_failed:" + (error.message ?: error.javaClass.simpleName))
        }
    }

    /**
     * RPC：固定一个“点击执行 Python 动作”的桌面快捷方式。
     *
     * iconPath 为空时用 iconText（默认 label）现场画一张数字/文字图标，
     * 例如 27 / 26 / 关。id 由 module+func+args 派生，重复调用只更新标签与
     * 图标，不会无限堆积重复图标。
     */
    @JvmStatic
    @JvmOverloads
    fun createActionShortcut(
        label: String,
        iconPath: String?,
        module: String,
        func: String,
        argsJson: String? = "{}",
        iconText: String? = null,
    ): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.O) {
            return errorResult("shortcut_requires_android_8")
        }
        val name = label.trim().ifBlank { "快捷动作" }
        val moduleName = module.trim()
        val funcName = func.trim()
        if (moduleName.isBlank() || funcName.isBlank()) {
            return errorResult("missing_python_module_or_func")
        }
        val args = argsJson?.takeIf { it.isNotBlank() } ?: "{}"
        val target = Intent(
            appContext,
            com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity::class.java
        ).apply {
            action = Intent.ACTION_VIEW
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
            putExtra(com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity.EXTRA_MODULE, moduleName)
            putExtra(com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity.EXTRA_FUNC, funcName)
            putExtra(com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity.EXTRA_ARGS, args)
            // 图标标签也带进 Intent：点击后 300ms 内目标的提示还没来，就先弹“<label> 已点击”
            putExtra(com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity.EXTRA_LABEL, name)
        }
        val customBitmap = iconPath?.takeIf { it.isNotBlank() }
            ?.let { path -> runCatching { BitmapFactory.decodeFile(path) }.getOrNull() }
        val text = iconText?.takeIf { it.isNotBlank() } ?: name
        val icon = if (customBitmap != null) {
            Icon.createWithBitmap(customBitmap)
        } else {
            Icon.createWithBitmap(buildTextIcon(text))
        }
        val digest = MessageDigest.getInstance("SHA-256")
            .digest("$moduleName|$funcName|$args".toByteArray())
            .take(4)
            .joinToString("") { "%02x".format(it.toInt() and 0xFF) }
        val shortcutId = "xime_action_" + digest
        return try {
            val manager = appContext.getSystemService(ShortcutManager::class.java)
                ?: return errorResult("shortcut_manager_unavailable")
            if (!manager.isRequestPinShortcutSupported) {
                return errorResult("pin_shortcut_not_supported")
            }
            val shortcut = ShortcutInfo.Builder(appContext, shortcutId)
                .setShortLabel(name)
                .setLongLabel(name)
                .setIcon(icon)
                .setIntent(target)
                .build()
            // 同 id 已存在时先原地更新，避免每次调用都新增一个图标
            runCatching { manager.updateShortcuts(listOf(shortcut)) }
            val requested = manager.requestPinShortcut(shortcut, null)
            JSONObject()
                .put("ok", requested)
                .put("requested", requested)
                .put("id", shortcutId)
                .put("label", name)
                .put("module", moduleName)
                .put("func", funcName)
                .put("args", args)
                .put("icon", if (customBitmap != null) "custom" else "text:$text")
                .put("need_confirm", true)
                .toString()
        } catch (error: Exception) {
            errorResult("create_action_shortcut_failed:" +
                (error.message ?: error.javaClass.simpleName))
        }
    }

    /** 画一张纯文字图标：深色圆角底 + 居中粗体文字，用做 27/26/关 这类数字图标。 */
    private fun buildTextIcon(text: String): Bitmap {
        val size = 192
        val bitmap = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(bitmap)
        val paint = Paint(Paint.ANTI_ALIAS_FLAG)
        paint.color = Color.parseColor("#1F2937")
        canvas.drawRoundRect(0f, 0f, size.toFloat(), size.toFloat(), 36f, 36f, paint)
        paint.color = Color.WHITE
        paint.typeface = android.graphics.Typeface.DEFAULT_BOLD
        paint.textAlign = Paint.Align.CENTER
        paint.textSize = when (text.length) {
            0, 1 -> 110f
            2 -> 96f
            3 -> 74f
            else -> 56f
        }
        val metrics = paint.fontMetrics
        val baseline = size / 2f - (metrics.ascent + metrics.descent) / 2f
        canvas.drawText(text, size / 2f, baseline, paint)
        return bitmap
    }

    /**
     * RPC：给已固定到桌面的 xime 快捷方式统一加前缀（默认 a），
     * 例如 关屏 -> a关屏、空调 -> a空调、报时 -> a报时。
     * 用 updateShortcuts 原地改标签，桌面位置与点击行为不变；单个失败只记录。
     */
    @JvmStatic
    @JvmOverloads
    fun renameShortcuts(prefix: String = "a"): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.O) {
            return errorResult("shortcut_requires_android_8")
        }
        val manager = appContext.getSystemService(ShortcutManager::class.java)
            ?: return errorResult("shortcut_manager_unavailable")
        val updated = JSONArray()
        val skipped = JSONArray()
        val failed = JSONArray()
        val payload = ArrayList<ShortcutInfo>()
        for (info in manager.getShortcuts(ShortcutManager.FLAG_MATCH_PINNED)) {
            val id = info.id
            val base = when {
                id.startsWith("xime_screen_off_") -> "关屏"
                id.startsWith("xime_midea_") -> "空调"
                id.startsWith("xime_time_toast_") -> "报时"
                else -> continue
            }
            val label = prefix + base
            try {
                payload.add(buildRenamedShortcut(appContext, id, label))
            } catch (error: Exception) {
                failed.put(JSONObject().put("id", id)
                    .put("error", error.message ?: error.javaClass.simpleName))
            }
        }
        if (payload.isNotEmpty()) {
            try {
                val ok = manager.updateShortcuts(payload)
                for (item in payload) {
                    val row = JSONObject().put("id", item.id).put("label", item.shortLabel)
                    if (ok) updated.put(row) else failed.put(row)
                }
            } catch (error: Exception) {
                for (item in payload) {
                    failed.put(JSONObject().put("id", item.id)
                        .put("error", error.message ?: error.javaClass.simpleName))
                }
            }
        }
        return JSONObject()
            .put("ok", failed.length() == 0)
            .put("updated", updated)
            .put("skipped", skipped)
            .put("failed", failed)
            .toString()
    }

    /** 构造通用动作宿主 Intent：ShortcutActionActivity 读取三个 extra 后调 Python。 */
    private fun actionIntent(
        appContext: Context,
        module: String,
        func: String,
        argsJson: String = "{}",
    ): Intent = Intent(
        appContext,
        com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity::class.java
    ).apply {
        action = Intent.ACTION_VIEW
        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
        putExtra(com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity.EXTRA_MODULE, module)
        putExtra(com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity.EXTRA_FUNC, func)
        putExtra(com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity.EXTRA_ARGS,
            argsJson.ifBlank { "{}" })
    }

    /** 按快捷方式 id 前缀重建一份同 id、换标签的 ShortcutInfo（intent/图标与原创建逻辑一致）。 */
    private fun buildRenamedShortcut(appContext: Context, id: String, label: String): ShortcutInfo {
        val builder = ShortcutInfo.Builder(appContext, id)
            .setShortLabel(label)
            .setLongLabel(label)
        when {
            id.startsWith("xime_screen_off_") -> builder
                .setIntent(actionIntent(appContext, "feature_shortcut", "run_screen_off_action"))
                .setIcon(Icon.createWithResource(appContext.packageName, com.kingzcheung.xime.R.drawable.ic_screen_off))
            id.startsWith("xime_time_toast_") -> builder
                .setIntent(actionIntent(appContext, "feature_shortcut", "show_time_action"))
                .setIcon(Icon.createWithBitmap(buildClockIcon()))
            else -> {
                val module = "midea_ui"
                builder.setExtras(android.os.PersistableBundle().apply {
                    putString(FeedbackActivity.EXTRA_MODULE, module)
                })
                builder.setIntent(Intent(appContext, FeedbackActivity::class.java).apply {
                    action = Intent.ACTION_VIEW
                    addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    putExtra(FeedbackActivity.EXTRA_MODULE, module)
                })
                val mideaIcon = com.kingzcheung.xime.R.drawable.ic_shortcut_midea
                builder.setIcon(Icon.createWithResource(appContext.packageName, mideaIcon))
            }
        }
        return builder.build()
    }

    /**
     * 启动时迁移旧版专用 Activity 的 pinned 快捷方式：
     * - ScreenOffActivity -> ShortcutActionActivity + feature_shortcut.run_screen_off_action
     * - ShortcutToastActivity -> ShortcutActionActivity + feature_shortcut.show_time_action
     * - MideaEntryActivity -> FeedbackActivity + python_module=midea_ui
     *
     * 旧类已删除，这里按旧 intent.component 精确识别并原地 updateShortcuts，
     * 保留原 id、标签与桌面位置；没有旧快捷方式时零改动。失败只降级。
     */
    @JvmStatic
    fun migrateLegacyShortcuts(): String {
        val appContext = context ?: return errorResult("controller_not_initialized")
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.O) {
            return errorResult("shortcut_requires_android_8")
        }
        val manager = appContext.getSystemService(ShortcutManager::class.java)
            ?: return errorResult("shortcut_manager_unavailable")
        val migrated = JSONArray()
        val failed = JSONArray()
        val payload = ArrayList<ShortcutInfo>()
        val oldScreenOff = "com.kingzcheung.xime.ui.shortcut.ScreenOffActivity"
        val oldTimeToast = "com.kingzcheung.xime.ui.shortcut.ShortcutToastActivity"
        val oldMideaEntry = "com.kingzcheung.xime.ui.shortcut.MideaEntryActivity"
        for (info in manager.getShortcuts(ShortcutManager.FLAG_MATCH_PINNED)) {
            val className = info.intent?.component?.className ?: continue
            val target = when (className) {
                oldScreenOff -> actionIntent(appContext, "feature_shortcut", "run_screen_off_action")
                oldTimeToast -> actionIntent(appContext, "feature_shortcut", "show_time_action")
                oldMideaEntry -> Intent(appContext, FeedbackActivity::class.java).apply {
                    action = Intent.ACTION_VIEW
                    addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_MULTIPLE_TASK)
                    putExtra(FeedbackActivity.EXTRA_MODULE, "midea_ui")
                }
                else -> continue
            }
            try {
                val builder = ShortcutInfo.Builder(appContext, info.id).setIntent(target)
                info.shortLabel?.toString()?.takeIf { it.isNotBlank() }?.let { builder.setShortLabel(it) }
                info.longLabel?.toString()?.takeIf { it.isNotBlank() }?.let { builder.setLongLabel(it) }
                payload.add(builder.build())
            } catch (error: Exception) {
                failed.put(JSONObject().put("id", info.id)
                    .put("error", error.message ?: error.javaClass.simpleName))
            }
        }
        if (payload.isNotEmpty()) {
            try {
                val ok = manager.updateShortcuts(payload)
                for (item in payload) {
                    val row = JSONObject().put("id", item.id)
                    if (ok) migrated.put(row) else failed.put(row)
                }
            } catch (error: Exception) {
                for (item in payload) {
                    failed.put(JSONObject().put("id", item.id)
                        .put("error", error.message ?: error.javaClass.simpleName))
                }
            }
        }
        return JSONObject()
            .put("ok", failed.length() == 0)
            .put("migrated", migrated)
            .put("failed", failed)
            .toString()
    }

    /** 默认图标：蓝色表盘（未指定自定义图标时使用）。 */
    private fun buildClockIcon(): Bitmap {
        val size = 192
        val bitmap = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(bitmap)
        val paint = Paint(Paint.ANTI_ALIAS_FLAG)
        paint.color = Color.parseColor("#1A73E8")
        canvas.drawCircle(size / 2f, size / 2f, size / 2f, paint)
        paint.color = Color.WHITE
        paint.style = Paint.Style.STROKE
        paint.strokeWidth = 12f
        canvas.drawCircle(size / 2f, size / 2f, size * 0.32f, paint)
        val cx = size / 2f
        val cy = size / 2f
        canvas.drawLine(cx, cy, cx, cy - size * 0.20f, paint)
        canvas.drawLine(cx, cy, cx + size * 0.15f, cy, paint)
        return bitmap
    }

    private fun errorResult(message: String): String =
        JSONObject().put("ok", false).put("error", message).toString()

    // ── 输入/候选直达测试入口（经 Chaquopy RPC 调用，无 IME 时返回错误）──
    private fun imeUnavailable(): String = errorResult("ime_not_active")

    /** RPC：直接设置编码并刷新候选，如 RpcUiController.imeType('hgi')。 */
    @JvmStatic
    fun imeType(code: String): String = imeBridge?.type(code) ?: imeUnavailable()

    /** RPC：真实敲入一个字符，如 RpcUiController.imeKey('h')。 */
    @JvmStatic
    fun imeKey(letter: String): String {
        if (letter.isEmpty()) return errorResult("empty_letter")
        return imeBridge?.pressKey(letter) ?: imeUnavailable()
    }

    /** RPC：按当前候选栏索引选词。 */
    @JvmStatic
    fun imePick(index: Int): String = imeBridge?.pick(index, null) ?: imeUnavailable()

    /** RPC：按索引和候选词身份选词，用于复现 UI 点击路径。 */
    @JvmStatic
    fun imePick(index: Int, expectedCandidate: String): String =
        imeBridge?.pick(index, expectedCandidate) ?: imeUnavailable()

    /** RPC：翻到 Rime 下一页。 */
    @JvmStatic
    fun imePageDown(): String = imeBridge?.pageDown() ?: imeUnavailable()

    /** RPC：翻到 Rime 上一页。 */
    @JvmStatic
    fun imePageUp(): String = imeBridge?.pageUp() ?: imeUnavailable()

    /** RPC：清空组合与候选栏。 */
    @JvmStatic
    fun imeReset(): String = imeBridge?.reset() ?: imeUnavailable()

    /** RPC：读当前完整输入/候选状态。 */
    @JvmStatic
    fun imeState(): String = imeBridge?.snapshot() ?: imeUnavailable()

    /** RPC：只读候选来源、学习频率与首屏英文缩略映射。 */
    @JvmStatic
    fun imeDiagnostics(): String = imeBridge?.diagnostics() ?: imeUnavailable()

    /** RPC：只读键盘窗口、输入连接/编辑器及当前输入候选状态。 */
    @JvmStatic
    fun imeUiSnapshot(): String = imeBridge?.uiSnapshot() ?: imeUnavailable()
}