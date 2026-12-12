package com.kingzcheung.xime.admin

import android.app.admin.DeviceAdminReceiver
import android.content.ComponentName
import android.content.Context

/**
 * 设备管理员/设备所有者组件。
 *
 * 只有显式执行 `adb shell dpm set-device-owner <包名>/.admin.XimeAdminReceiver`
 * 才会被系统激活；未激活时系统不会调用它，APK 安装/升级/使用行为与普通安装完全一致。
 *
 * 这里刻意不覆写任何回调，也不在 onEnabled 里做副作用：
 * 设备所有者相关的全部动作都由 RPC 显式触发，避免影响输入法主流程。
 */
class XimeAdminReceiver : DeviceAdminReceiver() {

    companion object {
        @JvmStatic
        fun component(context: Context): ComponentName =
            ComponentName(context.applicationContext, XimeAdminReceiver::class.java)
    }
}
