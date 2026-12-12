package com.kingzcheung.xime.util

import android.app.PendingIntent
import android.app.admin.DevicePolicyManager
import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageInstaller
import android.os.Build
import com.kingzcheung.xime.XimeApplication
import com.kingzcheung.xime.admin.XimeAdminReceiver
import org.json.JSONObject
import java.io.File
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/**
 * DeviceAdmin / DeviceOwner 静态桥，只给 Python RPC 用。
 *
 * 安全边界：
 * - 未执行 `dpm set-device-owner` 时，所有写操作直接返回“未授权”，不碰系统状态；
 * - 不做任何自动注册/自动激活，不影响 APK 安装、升级、卸载（不调用 setUninstallBlocked）；
 * - 所有方法内部 catch，异常只转为 JSON 错误，不向调用方抛。
 */
object AdminBridge {
    private const val ACTION_RESULT = "com.kingzcheung.xime.admin.PACKAGE_RESULT"
    private const val EXTRA_TOKEN = "xime.admin.token"

    @JvmStatic
    fun appContext(): Context = XimeApplication.instance.applicationContext

    @JvmStatic
    fun packageName(): String = XimeApplication.instance.packageName

    @JvmStatic
    fun sdkInt(): Int = Build.VERSION.SDK_INT

    @JvmStatic
    fun admin(): ComponentName = XimeAdminReceiver.component(XimeApplication.instance)

    @JvmStatic
    fun dpm(): DevicePolicyManager =
        XimeApplication.instance.getSystemService(Context.DEVICE_POLICY_SERVICE) as DevicePolicyManager

    /** 纯查询：未激活时全部为 false，不产生任何副作用。 */
    @JvmStatic
    fun status(): String {
        val ctx = XimeApplication.instance
        val dpm = dpm()
        val admin = admin()
        val owner = dpm.isDeviceOwnerApp(ctx.packageName)
        val profile = dpm.isProfileOwnerApp(ctx.packageName)
        return JSONObject()
            .put("ok", true)
            .put("package", ctx.packageName)
            .put("sdk", Build.VERSION.SDK_INT)
            .put("admin_component", admin.flattenToString())
            .put("is_admin", dpm.isAdminActive(admin))
            .put("is_device_owner", owner)
            .put("is_profile_owner", profile)
            .put("can_manage", owner || profile)
            .toString()
    }

    /** 静默安装 APK（仅设备所有者）。未授权时立即返回错误，不创建安装会话。 */
    @JvmStatic
    fun installApk(path: String, timeoutMs: Long): String {
        return try {
            val ctx = XimeApplication.instance
            if (!dpm().isDeviceOwnerApp(ctx.packageName)) {
                return err("install", "未获得设备所有者授权（需 adb 执行 dpm set-device-owner）")
            }
            val file = File(path)
            if (!file.isFile) return err("install", "APK 不存在: $path")
            val installer = ctx.packageManager.packageInstaller
            val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL)
            runCatching { params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED) }
            val sessionId = installer.createSession(params)
            installer.openSession(sessionId).use { session ->
                file.inputStream().use { input ->
                    session.openWrite("base.apk", 0, file.length()).use { out ->
                        input.copyTo(out)
                        session.fsync(out)
                    }
                }
                val (code, message) = commitAndWait(ctx, timeoutMs) { sender -> session.commit(sender) }
                JSONObject()
                    .put("ok", code == PackageInstaller.STATUS_SUCCESS)
                    .put("op", "install")
                    .put("session", sessionId)
                    .put("status", code)
                    .put("message", message)
                    .toString()
            }
        } catch (t: Throwable) {
            err("install", describe(t))
        }
    }

    /** 静默卸载（仅设备所有者）。 */
    @JvmStatic
    fun uninstallPackage(packageToRemove: String, timeoutMs: Long): String {
        return try {
            val ctx = XimeApplication.instance
            if (!dpm().isDeviceOwnerApp(ctx.packageName)) {
                return err("uninstall", "未获得设备所有者授权（需 adb 执行 dpm set-device-owner）")
            }
            val installer = ctx.packageManager.packageInstaller
            val (code, message) = commitAndWait(ctx, timeoutMs) { sender -> installer.uninstall(packageToRemove, sender) }
            JSONObject()
                .put("ok", code == PackageInstaller.STATUS_SUCCESS)
                .put("op", "uninstall")
                .put("status", code)
                .put("message", message)
                .toString()
        } catch (t: Throwable) {
            err("uninstall", describe(t))
        }
    }

    /**
     * 通用反射入口：把 DevicePolicyManager 的其余公开方法都暴露给 Python。
     *
     * types 取值：str / int / long / bool / component / null / strs（逗号分隔转 String[]）
     */
    @JvmStatic
    fun call(method: String, types: Array<String>, values: Array<String>): String {
        return try {
            val dpm = dpm()
            if (!dpm.isDeviceOwnerApp(packageName()) && !dpm.isAdminActive(admin())) {
                return err("call", "未获得设备管理员/设备所有者授权")
            }
            val args = Array<Any?>(types.size) { i -> convert(types[i], values.getOrNull(i)) }
            val target = dpm.javaClass.methods.firstOrNull { m ->
                m.name == method && m.parameterCount == args.size &&
                    m.parameterTypes.withIndex().all { (i, t) -> accepts(t, args[i]) }
            } ?: return err("call", "方法不存在或参数不匹配: $method")
            val ret = target.invoke(dpm, *args)
            JSONObject()
                .put("ok", true)
                .put("op", "call")
                .put("method", method)
                .put("result", ret?.toString() ?: "null")
                .toString()
        } catch (t: Throwable) {
            err("call", describe(t))
        }
    }

    private fun convert(type: String, value: String?): Any? = when (type) {
        "str" -> value ?: ""
        "int" -> (value ?: "0").toInt()
        "long" -> (value ?: "0").toLong()
        "bool" -> (value ?: "false").equals("true", true) || value == "1"
        "component" -> admin()
        "null" -> null
        "strs" -> (value ?: "").split(",").map { it.trim() }.filter { it.isNotEmpty() }.toTypedArray()
        else -> throw IllegalArgumentException("未知参数类型: $type")
    }

    private fun accepts(type: Class<*>, value: Any?): Boolean {
        if (value == null) return !type.isPrimitive
        if (type.isArray) return value is Array<*>
        return when (type) {
            java.lang.String::class.java -> value is String
            Integer.TYPE, java.lang.Integer::class.java -> value is Int
            java.lang.Long::class.java, java.lang.Long.TYPE -> value is Long
            java.lang.Boolean::class.java, java.lang.Boolean.TYPE -> value is Boolean
            else -> type.isInstance(value)
        }
    }

    private fun commitAndWait(
        ctx: Context,
        timeoutMs: Long,
        commit: (android.content.IntentSender) -> Unit,
    ): Pair<Int, String> {
        val token = UUID.randomUUID().toString()
        val latch = CountDownLatch(1)
        val status = AtomicInteger(PackageInstaller.STATUS_FAILURE)
        val message = AtomicReference("等待结果超时")
        val receiver = object : BroadcastReceiver() {
            override fun onReceive(c: Context, i: Intent) {
                if (i.getStringExtra(EXTRA_TOKEN) != token) return
                status.set(i.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE))
                message.set(i.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "")
                latch.countDown()
            }
        }
        val filter = IntentFilter(ACTION_RESULT)
        if (Build.VERSION.SDK_INT >= 33) {
            ctx.registerReceiver(receiver, filter, Context.RECEIVER_EXPORTED)
        } else {
            ctx.registerReceiver(receiver, filter)
        }
        try {
            val intent = Intent(ACTION_RESULT).setPackage(ctx.packageName).putExtra(EXTRA_TOKEN, token)
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or
                (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
            val pending = PendingIntent.getBroadcast(ctx, token.hashCode(), intent, flags)
            commit(pending.intentSender)
            latch.await(timeoutMs, TimeUnit.MILLISECONDS)
        } finally {
            runCatching { ctx.unregisterReceiver(receiver) }
        }
        return status.get() to message.get()
    }

    private fun describe(t: Throwable): String {
        val cause = t.cause ?: t
        return cause.javaClass.simpleName + ": " + (cause.message ?: "")
    }

    private fun err(op: String, message: String): String =
        JSONObject().put("ok", false).put("op", op).put("error", message).toString()
}
