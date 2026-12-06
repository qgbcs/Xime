package com.kingzcheung.xime.settings

import android.content.Context

/**
 * qgb 分支独有：SettingsPreferences 的个人设置项（分批抽取自 SettingsPreferences.kt）。
 * 目的：减少与上游 main 的代码纠缠，升级上游时只需处理极少量 hook。
 * 调用方式保持不变：SettingsPreferences.isRpcLogToDiskEnabled(context)。
 */
private const val KEY_RPC_LOG_TO_DISK = "rpc_log_to_disk"
private const val KEY_RPC_LOG_AUTO_WRAP = "rpc_log_auto_wrap"
private const val KEY_RPC_LOG_HEIGHT_DP = "rpc_log_height_dp"
private const val KEY_LAUNCHER_ICON_HIDDEN = "launcher_icon_hidden"
private const val KEY_CLIPBOARD_CLEAR_ALL_VISIBLE = "clipboard_clear_all_visible"
private const val KEY_SETTING_ITEM_VISIBLE_PREFIX = "setting_item_visible_"
private const val KEY_HANDWRITING_STROKE_WAIT_MS = "handwriting_stroke_wait_ms"
private const val KEY_HANDWRITING_FILTER_SYMBOLS = "handwriting_filter_symbols"
private const val KEY_DEPLOYMENT_DONE = "deployment_done"
private const val KEY_DEPLOYMENT_HASH = "deployment_hash"
private const val KEY_RIME_ASSETS_VERSION = "rime_assets_version"
private const val KEY_WEBDAV_URL = "webdav_url"
private const val KEY_WEBDAV_USERNAME = "webdav_username"
private const val KEY_WEBDAV_PASSWORD = "webdav_password"
private const val KEY_WEBDAV_PATH = "webdav_path"
private const val KEY_INSTALLED_MARKET_IDS = "installed_market_ids"
const val KEY_STT_MUTE_OTHERS = "stt_mute_others"
const val KEY_STT_FLOATING_LABEL = "stt_floating_label"
const val KEY_BACKGROUND_CAPTURE_ENABLED = "background_capture_enabled"
const val KEY_BACKGROUND_CAPTURE_WAKE_LOCK = "background_capture_wake_lock"
const val KEY_SWIPE_UP_HINTS_ENABLED = "swipe_up_hints_enabled"
const val KEY_SWIPE_DOWN_HINTS_ENABLED = "swipe_down_hints_enabled"
const val KEY_SHOW_PRESS_BUBBLE = "show_press_bubble"
const val HANDWRITING_STROKE_WAIT_MS_DEFAULT = 500

fun SettingsPreferences.isRpcLogToDiskEnabled(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_RPC_LOG_TO_DISK, false)
}

fun SettingsPreferences.setRpcLogToDiskEnabled(context: Context, enabled: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_RPC_LOG_TO_DISK, enabled).apply()
}

fun SettingsPreferences.isRpcLogAutoWrapEnabled(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_RPC_LOG_AUTO_WRAP, false)
}

fun SettingsPreferences.setRpcLogAutoWrapEnabled(context: Context, enabled: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_RPC_LOG_AUTO_WRAP, enabled).apply()
}

fun SettingsPreferences.getRpcLogHeightDp(context: Context): Float {
    return getPrefsPublic(context).getFloat(KEY_RPC_LOG_HEIGHT_DP, 1f)
}

fun SettingsPreferences.setRpcLogHeightDp(context: Context, heightDp: Float) {
    require(heightDp.isFinite() && heightDp >= 0f) { "RPC log height must be a finite non-negative value" }
    getPrefsPublic(context).edit().putFloat(KEY_RPC_LOG_HEIGHT_DP, heightDp.coerceAtMost(1000f)).apply()
}

fun SettingsPreferences.isLauncherIconHidden(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_LAUNCHER_ICON_HIDDEN, false)
}

fun SettingsPreferences.setLauncherIconHidden(context: Context, hidden: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_LAUNCHER_ICON_HIDDEN, hidden).apply()
}

/** 剪贴板面板右上角「清空剪贴板」按钮是否显示，默认显示。 */
fun SettingsPreferences.isClipboardClearAllVisible(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_CLIPBOARD_CLEAR_ALL_VISIBLE, true)
}

fun SettingsPreferences.setClipboardClearAllVisible(context: Context, visible: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_CLIPBOARD_CLEAR_ALL_VISIBLE, visible).apply()
}

/** 语音录音时是否请求音频焦点，静音/暂停其他应用（如抖音、音乐）的播放。 */
fun SettingsPreferences.isSttMuteOthers(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_STT_MUTE_OTHERS, false)
}

fun SettingsPreferences.setSttMuteOthers(context: Context, mute: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_STT_MUTE_OTHERS, mute).apply()
}

/** 是否在语音录音/识别期间通过系统悬浮窗（键盘窗口之外）显示状态。 */
fun SettingsPreferences.isSttFloatingLabel(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_STT_FLOATING_LABEL, false)
}

fun SettingsPreferences.setSttFloatingLabel(context: Context, enabled: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_STT_FLOATING_LABEL, enabled).apply()
}

fun SettingsPreferences.getHandwritingStrokeWaitMs(context: Context): Int =
    getPrefsPublic(context).getInt(
        KEY_HANDWRITING_STROKE_WAIT_MS,
        HANDWRITING_STROKE_WAIT_MS_DEFAULT
    ).coerceIn(SettingsPreferences.HANDWRITING_STROKE_WAIT_MS_MIN, SettingsPreferences.HANDWRITING_STROKE_WAIT_MS_MAX)

fun SettingsPreferences.setHandwritingStrokeWaitMs(context: Context, ms: Int) {
    getPrefsPublic(context).edit().putInt(
        KEY_HANDWRITING_STROKE_WAIT_MS,
        ms.coerceIn(SettingsPreferences.HANDWRITING_STROKE_WAIT_MS_MIN, SettingsPreferences.HANDWRITING_STROKE_WAIT_MS_MAX)
    ).apply()
}

fun SettingsPreferences.isHandwritingFilterSymbolsEnabled(context: Context): Boolean =
    getPrefsPublic(context).getBoolean(KEY_HANDWRITING_FILTER_SYMBOLS, true)

fun SettingsPreferences.setHandwritingFilterSymbolsEnabled(context: Context, enabled: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_HANDWRITING_FILTER_SYMBOLS, enabled).apply()
}

fun SettingsPreferences.isBackgroundCaptureEnabled(context: Context): Boolean =
    getPrefsPublic(context).getBoolean(KEY_BACKGROUND_CAPTURE_ENABLED, false)

fun SettingsPreferences.setBackgroundCaptureEnabled(context: Context, enabled: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_BACKGROUND_CAPTURE_ENABLED, enabled).apply()
}

fun SettingsPreferences.isBackgroundCaptureWakeLockEnabled(context: Context): Boolean =
    getPrefsPublic(context).getBoolean(KEY_BACKGROUND_CAPTURE_WAKE_LOCK, false)

fun SettingsPreferences.setBackgroundCaptureWakeLockEnabled(context: Context, enabled: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_BACKGROUND_CAPTURE_WAKE_LOCK, enabled).apply()
}

fun SettingsPreferences.isSettingItemVisible(context: Context, itemId: String): Boolean {
    require(itemId.matches(Regex("[a-z][a-z0-9_]*"))) { "Invalid setting item ID: $itemId" }
    return getPrefsPublic(context).getBoolean(
        "$KEY_SETTING_ITEM_VISIBLE_PREFIX$itemId",
        itemId !in SettingItems.hiddenByDefault
    )
}

fun SettingsPreferences.setSettingItemVisible(context: Context, itemId: String, visible: Boolean) {
    require(itemId.matches(Regex("[a-z][a-z0-9_]*"))) { "Invalid setting item ID: $itemId" }
    getPrefsPublic(context).edit()
        .putBoolean("$KEY_SETTING_ITEM_VISIBLE_PREFIX$itemId", visible)
        .apply()
}

fun SettingsPreferences.isDeploymentDone(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_DEPLOYMENT_DONE, false)
}

fun SettingsPreferences.setDeploymentDone(context: Context, done: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_DEPLOYMENT_DONE, done).apply()
}

fun SettingsPreferences.getDeploymentHash(context: Context): String {
    return getPrefsPublic(context).getString(KEY_DEPLOYMENT_HASH, "") ?: ""
}

fun SettingsPreferences.setDeploymentHash(context: Context, hash: String) {
    getPrefsPublic(context).edit().putString(KEY_DEPLOYMENT_HASH, hash).apply()
}

fun SettingsPreferences.getRimeAssetsVersion(context: Context): Int {
    return getPrefsPublic(context).getInt(KEY_RIME_ASSETS_VERSION, 0)
}

fun SettingsPreferences.setRimeAssetsVersion(context: Context, version: Int) {
    getPrefsPublic(context).edit().putInt(KEY_RIME_ASSETS_VERSION, version).apply()
}

fun SettingsPreferences.isSwipeUpHintsEnabled(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_SWIPE_UP_HINTS_ENABLED, true)
}

fun SettingsPreferences.setSwipeUpHintsEnabled(context: Context, enabled: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_SWIPE_UP_HINTS_ENABLED, enabled).apply()
}

fun SettingsPreferences.isSwipeDownHintsEnabled(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_SWIPE_DOWN_HINTS_ENABLED, true)
}

fun SettingsPreferences.setSwipeDownHintsEnabled(context: Context, enabled: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_SWIPE_DOWN_HINTS_ENABLED, enabled).apply()
}

fun SettingsPreferences.shouldShowPressBubble(context: Context): Boolean {
    return getPrefsPublic(context).getBoolean(KEY_SHOW_PRESS_BUBBLE, true)
}

fun SettingsPreferences.setShowPressBubble(context: Context, show: Boolean) {
    getPrefsPublic(context).edit().putBoolean(KEY_SHOW_PRESS_BUBBLE, show).apply()
}

fun SettingsPreferences.getWebDavUrl(context: Context): String {
    return getPrefsPublic(context).getString(KEY_WEBDAV_URL, "") ?: ""
}

fun SettingsPreferences.setWebDavUrl(context: Context, url: String) {
    getPrefsPublic(context).edit().putString(KEY_WEBDAV_URL, url).apply()
}

fun SettingsPreferences.getWebDavUsername(context: Context): String {
    return getPrefsPublic(context).getString(KEY_WEBDAV_USERNAME, "") ?: ""
}

fun SettingsPreferences.setWebDavUsername(context: Context, username: String) {
    getPrefsPublic(context).edit().putString(KEY_WEBDAV_USERNAME, username).apply()
}

fun SettingsPreferences.getWebDavPassword(context: Context): String {
    return getPrefsPublic(context).getString(KEY_WEBDAV_PASSWORD, "") ?: ""
}

fun SettingsPreferences.setWebDavPassword(context: Context, password: String) {
    getPrefsPublic(context).edit().putString(KEY_WEBDAV_PASSWORD, password).apply()
}

fun SettingsPreferences.getWebDavPath(context: Context): String {
    return getPrefsPublic(context).getString(KEY_WEBDAV_PATH, "xime") ?: "xime"
}

fun SettingsPreferences.setWebDavPath(context: Context, path: String) {
    getPrefsPublic(context).edit().putString(KEY_WEBDAV_PATH, path).apply()
}

fun SettingsPreferences.getInstalledMarketIds(context: Context): Set<String> =
    getPrefsPublic(context).getStringSet(KEY_INSTALLED_MARKET_IDS, emptySet())?.toSet() ?: emptySet()

fun SettingsPreferences.addInstalledMarketId(context: Context, id: String) {
    val cur = getInstalledMarketIds(context).toMutableSet()
    if (cur.add(id)) {
        getPrefsPublic(context).edit().putStringSet(KEY_INSTALLED_MARKET_IDS, cur).apply()
    }
}

fun SettingsPreferences.removeInstalledMarketId(context: Context, id: String) {
    val cur = getInstalledMarketIds(context).toMutableSet()
    if (cur.remove(id)) {
        getPrefsPublic(context).edit().putStringSet(KEY_INSTALLED_MARKET_IDS, cur).apply()
    }
}

/**
 * 每页候选词数缺省值：schema 里的 page_size 来自 PC 版（5），太短。
 * 放在 object 外，便于纯 JVM 单测直接校验，不触发 SettingsPreferences 的
 * 静态初始化（会拉起 ToolbarButton → Compose 图标）。
 */
internal const val DEFAULT_CANDIDATE_PAGE_SIZE = 30

/** 设备上存了正数就用设备值（以设备设置为准），未设置/非法值回落 30。 */
internal fun effectivePageSize(storedValue: Int): Int {
return if (storedValue > 0) storedValue else DEFAULT_CANDIDATE_PAGE_SIZE
}
